#!/usr/bin/env python3
"""Generate a SYNTHETIC night of N360 data in the exact row format the loader expects.

    python3 sample_data/generate_synthetic.py --out sample_data/rows --last-day 2026-11-19
    python3 sample_data/generate_synthetic.py --out sample_data/nights --nights 14 --bad-night 9 --forecast-backfill 150
        # 14 consecutive nights ending on --last-day, one folder each: <out>/<data_date>/rows/
        # Night 9 (1-based) is broken on purpose so load.py refuses it (line_measured_reconciles fails).

Every company, VA, contract and number here is invented. Nothing comes from real data. The
generator exists so the project can be built and tested anywhere, with every edge case the real
data has, and so load.py's eight data checks pass on it exactly as they do on a real night.

Edge cases deliberately present (and what each one tests):
  Bluebird Air        3 lines sharing ONE pooled entitlement (pool measured once; pooled lines have no billed)
  Pinecrest Retail    meaningful-engagement contract rule (billable < engaged) on Chat and Email;
                      Voice contracted but not implemented (measure 'not implemented', used NULL)
  Atlas Streaming     all-conversations contract rule, far above billed (~300%)
  Harbor Telecom      Voice 'not measurable' (contract unit the platform does not count); Chat crossing
                      billed within ~30 days
  Juniper Bank        two Chat lines with the same start date (line_key must stay unique)
  Summit Games        a VA read by the conversation-records reader: no handoff data (handoffs NULL)
  Lakeside Insurance  an Email VA that goes silent for the last 9 days (anomaly: went silent)
  Northwind Outfitters a normal account; joins a cross-account spike with Bluebird and Harbor
  Cedar Logistics     an unbilled VA (no contract line); and two more with no conversations in the last 30 days
                      (27 Nov 2026: real data had one and something broke): Cedar Kiosk read every day at 0 for
                      60 days, Cedar Legacy whose rows stop 40 days before the last day (see QUIET_VAS)
  Kestrel Travel      a line running ahead of its term but under billed (pace amber: gap > 10 points)
  Orchid Health       anomaly v2 cases on one VA and line: containment drop and measure gap over the last 2 weeks,
                      and a one-day surge 2 days before the last day that pulls the crossing date > 14 days earlier
  Maple Clinics       contract states: Chat too early to tell (started 20 days before the last day), Email billed not
                      recorded (blank on the sheet, no pool), SMS unmapped (no VA yet), Voice under review (rule pending)
  Willow Energy       renewal risk: under half of billed used with under 120 days left; its VA's conversations fall
                      by 45% over the last 3 weeks (needs attention: 1,000+ conversations down 25%+)
A same-day spike hits Northwind, Bluebird and Harbor 6 days before the last day (cross-account event).
Phase 2 tables (proposed design) are generated too; see phase2() for what is planted.

Multi-night mode (--nights): every day's numbers come from per-VA random streams, so a day reads the
same on every night that includes it; the planted events stay on fixed dates (anchored to --last-day);
and the newest 2 days of each night read slightly low (still settling) and are complete the next night.
"""
import argparse, datetime as dt, json, math, os, random, uuid

SEED = 20261119
R = random.Random(SEED)
HIST_FROM = dt.date(2025, 1, 1)


def uid(name):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'synthetic/' + name))


def days(a, b):
    n = (b - a).days + 1
    return [a + dt.timedelta(i) for i in range(n)]


def sheet(d):
    return f'{d.day}-{d.strftime("%b")}-{d.year}'


def daily_series(base, start, last, weekend=0.55, growth=0.0, noise=0.12, rng=R):
    """conversations per day: weekly shape, gentle growth, noise; 0 before start"""
    out = {}
    for d in days(HIST_FROM, last):
        if d < start:
            out[d] = 0
            continue
        t = (d - start).days
        wk = weekend if d.weekday() >= 5 else 1.0
        v = base * wk * (1 + growth * t / 365) * (1 + rng.uniform(-noise, noise))
        out[d] = max(0, int(round(v)))
    return out


STALE = {}            # --stale SOURCE=DAYS
ORCHID_BILLED = 100000
SETTLING = [0.97, 0.90]   # multi-night: share of the final count read on the second-newest and newest day


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'rows'))
    ap.add_argument('--last-day', default='2026-11-19', help='last data day (the window ends 23:59 UTC that day)')
    ap.add_argument('--nights', type=int, default=1, help='N consecutive nights ending on --last-day, one folder each')
    ap.add_argument('--bad-night', type=int, help='1-based night to break on purpose (multi-night only)')
    ap.add_argument('--forecast-backfill', type=int, default=0, metavar='DAYS',
                    help='also write forecast_history.ndjson: the forecast each of the DAYS nights before the first '
                         'generated night would have stored (so accuracy can be tested without DAYS loads)')
    ap.add_argument('--stale', action='append', default=[], metavar='SOURCE=DAYS',
                    help='make a source stale: its last day is DAYS before the data-through day (repeatable), '
                         'e.g. --stale containment_days=3')
    a = ap.parse_args()
    global STALE
    STALE = {k: int(v) for k, v in (x.split('=') for x in a.stale)}
    final = dt.date.fromisoformat(a.last_day)
    if a.nights == 1 and not a.bad_night:
        generate(final, final, a.out, multi=False, backfill_days=a.forecast_backfill, backfill_until=final)
        return
    if a.bad_night and not 1 <= a.bad_night <= a.nights:
        ap.error('--bad-night must be between 1 and --nights')
    for i in range(1, a.nights + 1):
        last = final - dt.timedelta(a.nights - i)
        out = os.path.join(a.out, (last + dt.timedelta(1)).isoformat(), 'rows')
        first = i == 1      # the backfill rides on the first night: only nights before the run are filled
        generate(last, final, out, multi=True, bad=(i == a.bad_night),
                 backfill_days=a.forecast_backfill if first else 0, backfill_until=last if first else None)


def generate(last, anchor, out, multi, bad=False, backfill_days=0, backfill_until=None):
    """one night: data through `last`; planted events dated from `anchor` (the final night's last day)"""
    data_date = last + dt.timedelta(1)
    run_id = str(uuid.uuid4())
    T = {t: [] for t in ['account', 'va', 'contract_line', 'line_va', 'pool', 'rule', 'source', 'va_day',
                         'line_day', 'line_day_billable', 'forecast', 'line_totals_history',
                         'va_config_snapshot', 'playbook_day', 'cortex_day', 'explorer_day', 'ps_ticket',
                         'feature_window', 'va_adoption', 'playbook_window', 'cortex_user_day']}

    # ── rules
    rules = {
        'pinecrest-sow-2g': dict(kind='meaningful_engagement', status='active', label='Meaningful engagement (Pinecrest SOW, section 2G)',
                                 contract_text='[SYNTHETIC] Only contacts that require meaningful engagement by the AI count toward volume.',
                                 counts='Counts: the AI performs substantive processing of a customer message.'),
        'atlas-msa-a': dict(kind='all_conversations', status='active', label='Conversations (Atlas MSA, Exhibit A)',
                            contract_text='[SYNTHETIC] Every conversation counts.', counts='Counts: every conversation a user starts.'),
        'orchid-sow-4b': dict(kind='meaningful_engagement', status='active', label='Meaningful engagement (Orchid SOW, section 4B)',
                              contract_text='[SYNTHETIC] Contacts with meaningful engagement count toward volume.',
                              counts='Counts: the AI resolves or substantively handles the contact.'),
        'bluebird-sow-3c': dict(kind='contained', status='pending_probe', label='Contained conversations (Bluebird SOW, section 3C)',
                                contract_text='[SYNTHETIC] Contained conversations only.', counts='Not live: probe pending.'),
        'maple-sow-5a': dict(kind='meaningful_engagement', status='pending_probe', label='Resolved calls (Maple SOW, section 5A)',
                             contract_text='[SYNTHETIC] Calls the AI resolves count toward volume.',
                             counts='Not live: probe pending. Measured on engaged until it is.'),
    }
    rule_hash = {k: uuid.uuid5(uuid.NAMESPACE_URL, k).hex[:12] for k in rules}

    # ── world: account -> lines; each line: channel, start, end, billed, va list [(name, channel, base, extra)]
    # extra keys: rule, pool, unmeasured, not_impl, cm (conversation records), silent_days, spike
    W = [
        ('Northwind Outfitters', [dict(ch='Chat', start='2026-02-01', months=12, billed=400000, vas=[('Northwind Chat', 'Chat', 1100, dict(spike=True))])]),
        ('Bluebird Air', [dict(ch='Chat', start='2026-01-29', months=12, billed=None, pool=0, vas=[('Bluebird Web', 'Chat', 9000, dict(spike=True))]),
                          dict(ch='InApp', start='2026-01-29', months=12, billed=None, pool=0, vas=[('Bluebird App', 'InApp', 6000, dict(spike=True))]),
                          dict(ch='SMS', start='2026-01-29', months=12, billed=None, pool=0, vas=[('Bluebird SMS', 'SMS', 1500, {})])]),
        ('Pinecrest Retail', [dict(ch='Chat', start='2026-04-01', months=12, billed=210000, rule='pinecrest-sow-2g', vas=[('Pinecrest Chat', 'Chat', 1800, dict(growth=0.6))]),
                              dict(ch='Email', start='2026-04-01', months=12, billed=150000, rule='pinecrest-sow-2g', vas=[('Pinecrest Email', 'Email', 420, {})]),
                              dict(ch='Voice', start='2026-04-01', months=12, billed=140000, not_impl=True, vas=[])]),
        ('Atlas Streaming', [dict(ch='Chat', start='2025-11-10', months=12, billed=750000, rule='atlas-msa-a', vas=[('Atlas Help', 'Chat', 6500, {})])]),
        ('Harbor Telecom', [dict(ch='Chat', start='2026-01-22', months=12, billed=95000, vas=[('Harbor Chat', 'Chat', 380, dict(spike=True))]),
                            dict(ch='Voice', start='2025-07-03', months=24, billed=None, unmeasured=True, unit='[SYNTHETIC] resolved calls',
                                 vas=[('Harbor IVR', 'Voice', 15000, {})])]),
        ('Juniper Bank', [dict(ch='Chat', start='2026-01-22', months=12, billed=80000, sheet_customer='Juniper Chat', vas=[('Juniper Chat', 'Chat', 260, {})]),
                          dict(ch='Chat', start='2026-01-22', months=12, billed=80000, sheet_customer='Juniper Marketing', vas=[('Juniper Marketing', 'Chat', 230, {})])]),
        ('Summit Games', [dict(ch='Chat', start='2026-09-05', months=12, billed=900000, vas=[('Summit NCW', 'Chat', 2400, dict(cm=True))])]),
        ('Lakeside Insurance', [dict(ch='Email', start='2025-11-30', months=12, billed=60000, vas=[('Lakeside Email', 'Email', 32, dict(silent_days=9))])]),
        ('Kestrel Travel', [dict(ch='Chat', start='2026-03-01', months=12, billed=125000, vas=[('Kestrel Chat', 'Chat', 540, {})])]),
        ('Orchid Health', [dict(ch='Chat', start='2026-03-15', months=12, billed=ORCHID_BILLED, rule='orchid-sow-4b', ratio_drop=True,
                                vas=[('Orchid Chat', 'Chat', 500, dict(handoff_up=True, pace_jump=True))])]),
        # contract states (dashboard review, 25 Nov 2026): too early to tell (started 20 days before the last day),
        # billed not recorded (blank on the sheet, no pool), unmapped (no VA on the line yet), under review (its
        # contract rule is pending, so measured on engaged for now)
        ('Maple Clinics', [dict(ch='Chat', start=(anchor - dt.timedelta(20)).isoformat(), months=12, billed=50000,
                                vas=[('Maple Chat', 'Chat', 140, {})]),
                           dict(ch='Email', start='2026-02-01', months=12, billed=None, vas=[('Maple Email', 'Email', 60, {})]),
                           dict(ch='SMS', start='2026-02-01', months=12, billed=30000, vas=[]),
                           dict(ch='Voice', start='2026-02-01', months=12, billed=90000, rule='maple-sow-5a', rule_pending=True,
                                vas=[('Maple Voice', 'Voice', 110, {})])]),
        # renewal risk: under half used with under 120 days left
        # ... and a busy VA whose conversations fell by a third over the last 3 weeks (needs attention)
        ('Willow Energy', [dict(ch='Chat', start='2026-01-15', months=12, billed=190000, vas=[('Willow Chat', 'Chat', 150, dict(decline=True))])]),
    ]
    pool_def = dict(account='Bluebird Air', pool=0, name='Bluebird Air: 3 lines, pooled entitlement', billed=3000000, start='2026-01-29')

    spike_day = anchor - dt.timedelta(6)
    va_daily = {}          # va name -> {day: (conv, engaged, handoffs)}
    acct_rows = []
    for acct, lines in W:
        acct_rows.append(acct)
        T['account'].append(dict(account=acct, display_name=acct, rocketlane_account_id=100000 + len(acct_rows),
                                 csm_rocketlane=f'csm{len(acct_rows)}@example.com', run_id=run_id))
        for idx, L in enumerate(lines):
            start = dt.date.fromisoformat(L['start'])
            end = dt.date(start.year + (start.month - 1 + L['months']) // 12, (start.month - 1 + L['months']) % 12 + 1, 1) - dt.timedelta(1)
            L['start_d'], L['end_d'] = start, end
            for (vname, vch, base, ex) in L['vas']:
                rn = random.Random(f'{SEED}/noise/{vname}') if multi else R      # per-VA streams: a day reads
                rr = random.Random(f'{SEED}/ratio/{vname}') if multi else R      # the same on every night
                conv = daily_series(base, HIST_FROM if not ex.get('cm') else start, last, growth=ex.get('growth', 0.0), rng=rn)
                rows = {}
                for d, c in conv.items():
                    if ex.get('silent_days') and d > anchor - dt.timedelta(ex['silent_days']):
                        c = 0
                    if ex.get('spike') and d == spike_day:
                        c = int(c * 2.6)
                    if ex.get('decline') and d > anchor - dt.timedelta(21):
                        c = int(c * 0.55)                             # needs attention: conversations down 25%+
                    if ex.get('pace_jump') and d == anchor - dt.timedelta(2):
                        c = c * 14                                    # anomaly v2: crossing date jumps earlier
                    if multi and (last - d).days < len(SETTLING):
                        c = int(c * SETTLING[-1 - (last - d).days])
                    e = int(round(c * rr.uniform(0.82, 0.9)))
                    h = None if ex.get('cm') else int(round(e * rr.uniform(0.4, 0.6)))
                    if ex.get('handoff_up') and d > anchor - dt.timedelta(14):
                        h = int(round(e * 0.78))                      # anomaly v2: containment drop
                    rows[d] = (c, e, h)
                va_daily[vname] = (acct, vch, ex, rows)

    # ── VA reference rows + va_day
    def va_row(vname, acct, vch, ex, on_contract=True, line_label=''):
        bot = uid('bot/' + vname)
        live = uid('live/' + vname)
        src = 'conversation_records' if ex.get('cm') else 'aggregate'
        T['va'].append(dict(bot_id=bot, live_ref=live, consumption_source=src, account=acct, va_name=vname, region='US',
                            channels=[vch], line_labels=[line_label] if line_label else [], contract_start=None,
                            on_contract=on_contract, run_id=run_id))
        for d, (c, e, h) in sorted(va_daily[vname][3].items()):
            T['va_day'].append(dict(day=d.isoformat(), account=acct, bot_id=bot, live_ref=live, consumption_source=src,
                                    region='US', conversations=c, engaged=e, handoffs=h, run_id=run_id))
        return bot, live, src

    # unbilled VA
    cedar = daily_series(90, dt.date(2026, 5, 29), last, rng=random.Random(f'{SEED}/noise/Cedar Ops Chat') if multi else R)
    va_daily['Cedar Ops Chat'] = ('Cedar Logistics', 'Chat', {}, {d: (c, int(c * .85), int(c * .4)) for d, c in cedar.items()})
    T['account'].append(dict(account='Cedar Logistics', display_name='Cedar Logistics', rocketlane_account_id=100099,
                             csm_rocketlane='csm9@example.com', run_id=run_id))
    # VAs with no conversations in the last 30 days (27 Nov 2026: real data had one and something broke; the tests
    # must see both shapes): read every day at 0, and rows that stop altogether
    for vname, acct, base, since, shape in QUIET_VAS:
        q = daily_series(base, since, last, rng=random.Random(f'{SEED}/noise/{vname}') if multi else R)
        rows = {}
        for d, c in q.items():
            if d > anchor - dt.timedelta(60 if shape == 'zeros' else 40):
                if shape == 'stopped':
                    continue                                  # no row at all: the reader stopped seeing the VA
                c = 0                                         # read, and zero
            rows[d] = (c, int(c * .85), int(c * .4))
        va_daily[vname] = (acct, 'Chat', {}, rows)

    pool_members, pool_used, pool_last30 = [], 0, 0
    pool_meas, fc_series = {}, []          # daily measure per forecast series, for the forecast-history backfill
    for acct, lines in W:
        for idx, L in enumerate(lines):
            sc = L.get('sheet_customer', acct)
            lk = f"{sc}|{L['ch']}|{sheet(L['start_d'])}"
            skey = f'{acct}|{idx}'
            rule = L.get('rule')
            kind = rules[rule]['kind'] if rule and not L.get('rule_pending') else None   # a pending rule measures on engaged
            line_days = [d for d in days(L['start_d'], last)]
            conv = {d: 0 for d in line_days}; eng = dict(conv)
            for (vname, vch, base, ex) in L['vas']:
                bot, live, src = va_row(vname, acct, vch, ex, True, f"{acct} · {L['ch']}")
                T['line_va'].append(dict(line_key=lk, account=acct, bot_id=bot, va_name=vname, live_ref=live, consumption_source=src,
                                         region='US', mapping_basis='[SYNTHETIC] sheet VA ID', run_id=run_id))
                for d in line_days:
                    c, e, h = va_daily[vname][3][d]
                    conv[d] += c; eng[d] += e
            billable = None
            if kind == 'meaningful_engagement':
                billable = {d: int(eng[d] * (0.55 if L.get('ratio_drop') and d > anchor - dt.timedelta(14) else 0.86))
                            for d in line_days}                       # ratio_drop: anomaly v2 measure gap
                for d in line_days:
                    T['line_day_billable'].append(dict(day=d.isoformat(), account=acct, line_key=lk, rule_id=rule, rule_hash=rule_hash[rule],
                                                       conversations=conv[d], engaged_flag=eng[d], billable=billable[d], run_id=run_id))
            meas = conv if kind == 'all_conversations' else billable if billable else eng
            if L.get('not_impl'):
                measure, used, last30 = 'not implemented', None, None
            elif L.get('unmeasured'):
                measure, used, last30 = 'not measurable', None, None
            elif not L['vas']:                                      # unmapped: no VA on the line, nothing read
                measure, used, last30 = 'engaged', None, None
            else:
                measure = ('conversations (contract rule)' if kind == 'all_conversations' else 'billable (contract rule)' if kind else 'engaged')
                used = sum(meas.values()); last30 = sum(v for d, v in meas.items() if d > last - dt.timedelta(30))
            if L['vas'] and not L.get('not_impl'):
                for d in line_days:
                    T['line_day'].append(dict(day=d.isoformat(), account=acct, series_key=skey, kind='line', bot_id=None,
                                              conversations=conv[d], engaged=eng[d], measured=meas[d], run_id=run_id))
            billed = L['billed']
            pct = round(used / billed * 100, 2) if (used is not None and billed) else None
            term = (L['end_d'] - L['start_d']).days + 1
            T['contract_line'].append(dict(
                line_key=lk, series_key=skey, account=acct, idx=idx, sheet_customer=sc, channel=L['ch'],
                start_date=L['start_d'].isoformat(), end_date=L['end_d'].isoformat(), billed=billed,
                billed_as_stored=f'{billed:,}' if billed else '', csm_sheet='[SYNTHETIC] CSM', segment='Enterprise',
                pool_id=L.get('pool'), rule_id=rule, term_days=term, sheet_billed=billed, unit=L.get('unit', ''),
                measure=measure, rule_kind=kind, not_implemented=bool(L.get('not_impl')), unmeasured=bool(L.get('unmeasured')),
                reported_measured=used, reported_last30_measured=last30,
                reported_engaged_flag=sum(eng.values()) if L['vas'] else None,
                reported_consumed_convs=sum(conv.values()) if L['vas'] else None,
                reported_billable=sum(billable.values()) if billable else None,
                reported_pct_page=None if L.get('pool') is not None else pct, run_id=run_id))
            T['line_totals_history'].append(dict(data_date=data_date.isoformat(), run_id=run_id, account=acct, line_key=lk, billed=billed,
                                                 measure=measure, consumed_convs=sum(conv.values()) if L['vas'] else None,
                                                 consumed_measured=used, engaged_flag=sum(eng.values()) if L['vas'] else None,
                                                 pct_billed_page=pct))
            if L.get('pool') is not None:
                pool_members.append(lk); pool_used += used or 0; pool_last30 += last30 or 0
                for d, v in meas.items():
                    pool_meas[d] = pool_meas.get(d, 0) + v
            elif used is not None and billed:
                T['forecast'].append(forecast_row(acct, skey, None, L['start_d'], L['end_d'], last, used, last30, billed, run_id))
                fc_series.append((acct, skey, None, L['start_d'], L['end_d'], billed, meas))

    # pool + its forecast
    ps = dt.date.fromisoformat(pool_def['start']); pe = dt.date(ps.year + 1, ps.month, ps.day) - dt.timedelta(1)
    T['pool'].append(dict(account=pool_def['account'], pool_id=0, name=pool_def['name'], billed=pool_def['billed'],
                          billed_basis='[SYNTHETIC] one entitlement across 3 lines', start_date=ps.isoformat(), end_date=pe.isoformat(),
                          line_keys=pool_members, run_id=run_id))
    T['forecast'].append(forecast_row('Bluebird Air', 'Bluebird Air|pool0', 0, ps, pe, last, pool_used, pool_last30, pool_def['billed'], run_id))
    fc_series.append(('Bluebird Air', 'Bluebird Air|pool0', 0, ps, pe, pool_def['billed'], pool_meas))

    # forecast history backfill (B15): the forecast each earlier night would have stored, for the nights before
    # `backfill_until` (the first generated night), so accuracy over 30/60/90 days can be tested without 90+ loads
    if backfill_days:
        T['forecast_history'] = []
        for k in range(backfill_days, 0, -1):
            t = backfill_until - dt.timedelta(k)            # data through t; the night is t + 1
            for acct, skey, pool, s0, e0, billed, m in fc_series:
                if t < s0:
                    continue
                used_t = sum(v for d, v in m.items() if d <= t)
                last30_t = sum(v for d, v in m.items() if t - dt.timedelta(30) < d <= t)
                f = forecast_row(acct, skey, pool, s0, e0, t, used_t, last30_t, billed, run_id)
                T['forecast_history'].append(dict(
                    data_date=(t + dt.timedelta(1)).isoformat(), run_id=run_id, account=acct, series_key=skey, pool_id=pool,
                    horizon=f['horizon'], rate_per_day=f['rate_per_day'], forecast_m3=f['forecast_m3'], billed=billed,
                    consumed=used_t, cross_date=f['cross_date'], exhaust_date=f['exhaust_date']))

    # unbilled VA rows and its daily series
    bot, live, src = va_row('Cedar Ops Chat', 'Cedar Logistics', 'Chat', {}, on_contract=False)
    for d, (c, e, h) in sorted(va_daily['Cedar Ops Chat'][3].items()):
        if d >= dt.date(2026, 5, 29):
            T['line_day'].append(dict(day=d.isoformat(), account='Cedar Logistics', series_key=f'Cedar Logistics|unbilled|{bot}',
                                      kind='unbilled', bot_id=bot, conversations=c, engaged=e, measured=e, run_id=run_id))

    for vname, acct, base, since, shape in QUIET_VAS:
        bot, live, src = va_row(vname, acct, 'Chat', {}, on_contract=False)
        for d, (c, e, h) in sorted(va_daily[vname][3].items()):
            T['line_day'].append(dict(day=d.isoformat(), account=acct, series_key=f'{acct}|unbilled|{bot}',
                                      kind='unbilled', bot_id=bot, conversations=c, engaged=e, measured=e, run_id=run_id))

    for rid, r in rules.items():
        T['rule'].append(dict(rule_id=rid, rule_hash=rule_hash[rid], kind=r['kind'], status=r['status'], label=r['label'],
                              contract_text=r['contract_text'], source_document='[SYNTHETIC] contract.pdf', counts_plain=r['counts'],
                              decisions='[SYNTHETIC]', lines_measured=sorted(x['line_key'] for x in T['contract_line']
                                                                if x['rule_id'] == rid and r['status'] == 'active'),
                              run_id=run_id))
    for sid, desc in [('consumption_days', 'Daily conversations and engaged per VA and per line'),
                      ('containment_days', 'Daily handoffs per VA'), ('consumption_rules', 'Contract-rule counts per line per day')]:
        T['source'].append(dict(source_id=sid, description='[SYNTHETIC] ' + desc, definition='', check_text='',
                                last_day=(last - dt.timedelta(STALE.get(sid, 0))).isoformat(), run_id=run_id))

    phase2(T, va_daily, last, anchor, run_id)

    if bad:   # a pipeline bug: one line's total disagrees with its daily series
        broken = next(x for x in T['contract_line'] if x['account'] == 'Northwind Outfitters')
        broken['reported_measured'] += 1

    os.makedirs(out, exist_ok=True)
    counts = {}
    for t, rows in T.items():
        with open(os.path.join(out, f'{t}.ndjson'), 'w') as f:
            for r in rows:
                f.write(json.dumps(r, separators=(',', ':')) + '\n')
        counts[t] = len(rows)
    run = dict(run_id=run_id, data_date=data_date.isoformat(), window_end=f'{last.isoformat()} 23:59:00',
               capture_utc=f'{data_date.isoformat()} 03:00:00', source_dir='synthetic', code_fingerprint='synthetic', row_counts=counts)
    with open(os.path.join(out, 'run.json'), 'w') as f:
        json.dump(run, f, indent=1)
    print('synthetic run', run_id, 'data', data_date.isoformat(), 'BROKEN ON PURPOSE' if bad else '',
          ' '.join(f'{k}={v}' for k, v in counts.items()))


def phase2(T, va_daily, last, anchor, run_id):
    """Phase 2 tables (proposed design, 02/08): weekly configuration reads, playbook executions, authoring
    sessions (Cortex), Explorer questions and support tickets. Own random streams keyed by name and day, so the
    core tables above are unchanged and a day reads the same on every night.
    Planted: Lakeside Email and Cedar Ops Chat on V7 (not current); Harbor Chat upgraded V8.1 -> V8.2 and Pinecrest
    Chat +2 V8 playbooks in the newest read; one built-but-idle playbook (Northwind 'Gift cards'); an ask shared by
    3 customers and one by 2; 4 tickets not tagged yet."""
    def rnd(*k):
        return random.Random('/'.join(map(str, (SEED, 'p2') + k)))
    mondays = sorted({last - dt.timedelta(last.weekday()) - dt.timedelta(7 * w) for w in range(8)})
    v7 = {'Lakeside Email': 'V7.4', 'Cedar Ops Chat': 'V7.9'}
    for vname, (acct, vch, ex, rows) in sorted(va_daily.items()):
        bot = uid('bot/' + vname)
        r = rnd('cfg', vname)
        pb, li, mcp, sup = r.randint(4, 14), r.randint(0, 40), r.randint(0, 2), r.randint(0, 3)
        for wk, m in enumerate(mondays):
            newest = m == mondays[-1]
            env = ep_env(vname, wk)
            ver = v7.get(vname, 'V8.2' if vname == 'Harbor Chat' and newest else ('V8.1' if vname == 'Harbor Chat' else 'V8.3'))
            T['va_config_snapshot'].append(dict(
                snapshot_date=m.isoformat(), account=acct, bot_id=bot, engine_version=ver, engine_major=int(ver[1]),
                v8_playbooks=0 if ver.startswith('V7') else pb + (2 if vname == 'Pinecrest Chat' and newest else 0),
                legacy_intents=li + (25 if ver.startswith('V7') else 0), mcp_servers_live=mcp, supervisory_rules_on=sup,
                env_product_type=env, ep_on=None if env is None else int(env != 'STATIC_ENV'), run_id=run_id))
        if vname in v7:
            continue
        books = ['[SYNTHETIC] Order status', '[SYNTHETIC] Refund request', '[SYNTHETIC] Store hours', '[SYNTHETIC] Password reset']
        books = books[:2 + rnd('books', vname).randint(0, 2)] + (['[SYNTHETIC] Gift cards'] if vname == 'Northwind Chat' else [])
        for d in (last - dt.timedelta(n) for n in range(59, -1, -1)):
            conv = rows.get(d, (0,))[0] or 0
            for b in books:
                ex_ = 0 if 'Gift cards' in b else int(conv * rnd('pbx', vname, b, d).uniform(0.02, 0.12))
                T['playbook_day'].append(dict(day=d.isoformat(), account=acct, bot_id=bot, playbook=b, executions=ex_, run_id=run_id))
    accounts = sorted({a for a, *_ in va_daily.values()})
    for acct in accounts:
        for d in (last - dt.timedelta(n) for n in range(89, -1, -1)):
            for ut, hi_s, hi_q in (('customer', 6, 15), ('staff', 4, 10)):
                r = rnd('use', acct, ut, d)
                weekday = d.weekday() < 5
                T['explorer_day'].append(dict(day=d.isoformat(), account=acct, user_type=ut,
                                              questions=r.randint(0, hi_q) if weekday else r.randint(0, 2), run_id=run_id))
    cortex = cortex_people(T, va_daily, last, run_id, rnd)
    adoption(T, va_daily, last, run_id, rnd, cortex)
    asks = [('Export conversations to CSV', 'Analytics', ['Atlas Streaming', 'Juniper Bank', 'Northwind Outfitters']),
            ('SMS opt-out keywords', 'Channels', ['Bluebird Air', 'Harbor Telecom']),
            ('Playbook version history', 'Playbooks', ['Pinecrest Retail']),
            ('Salesforce case sync', 'Integrations', ['Summit Games']),
            ('Weekly containment email', 'Analytics', ['Kestrel Travel'])]
    n = 0
    for ask, area, accts in asks:
        for a in accts:
            n += 1
            opened = anchor - dt.timedelta(rnd('tkt', n).randint(3, 80))
            if opened <= last:
                T['ps_ticket'].append(dict(ticket_id=f'SYN-{1000 + n}', account=a, opened=opened.isoformat(),
                                           title=f'[SYNTHETIC] {ask}', product_area=area, ask=ask,
                                           status=rnd('st', n).choice(['open', 'open', 'closed']), run_id=run_id))
    for a in ['Lakeside Insurance', 'Pinecrest Retail', 'Harbor Telecom', 'Cedar Logistics']:
        n += 1
        opened = anchor - dt.timedelta(rnd('tkt', n).randint(1, 20))
        if opened <= last:
            T['ps_ticket'].append(dict(ticket_id=f'SYN-{1000 + n}', account=a, opened=opened.isoformat(),
                                       title='[SYNTHETIC] Untriaged request', product_area=None, ask=None, status='open',
                                       run_id=run_id))


# unbilled VAs with no conversations in the last 30 days: (name, customer, conversations a day before, from, shape)
# At Cedar Logistics (unbilled only, already at risk, no Cortex) so no other planted case moves.
# Environment Promotion (N360-119): studio env_product_type per weekly read, oldest week 0 .. newest week 7. Everyone
# else reads STATIC_ENV (not on EP) every week. Planted:
#   Harbor Chat   STATIC_ENV, then DYNAMIC_ENV in the two newest reads (turned on: one change, off -> on)
#   Atlas Help    SYNTHETIC_OTHER_ENV every week: a value that is neither, so on EP (the rule is != 'STATIC_ENV')
#   Bluebird Web  DYNAMIC_ENV, then STATIC_ENV from week 5 (turned off: one change, on -> off)
#   Willow Chat   STATIC_ENV, not read in week 4, DYNAMIC_ENV from week 5 (one change, across the unread week)
#   Maple Voice   never read (NULL: "Not reported yet", never "Not on EP")
EP_PLAN = {'Harbor Chat': lambda w: 'DYNAMIC_ENV' if w >= 6 else 'STATIC_ENV',
           'Atlas Help': lambda w: 'SYNTHETIC_OTHER_ENV',
           'Bluebird Web': lambda w: 'STATIC_ENV' if w >= 5 else 'DYNAMIC_ENV',
           'Willow Chat': lambda w: None if w == 4 else 'DYNAMIC_ENV' if w >= 5 else 'STATIC_ENV',
           'Maple Voice': lambda w: None}


def ep_env(vname, week):
    return EP_PLAN.get(vname, lambda w: 'STATIC_ENV')(week)


QUIET_VAS = [('Cedar Kiosk', 'Cedar Logistics', 70, dt.date(2026, 3, 1), 'zeros'),
             ('Cedar Legacy', 'Cedar Logistics', 120, dt.date(2026, 2, 1), 'stopped')]
CORTEX_FROM = dt.date(2026, 10, 5)          # the Cortex source starts here (docs/25)
CORTEX_QUIET = {'Willow Energy', 'Lakeside Insurance', 'Cedar Logistics', 'Summit Games'}
PLAYBOOKS = ['Order status', 'Refund request', 'Store hours', 'Password reset', 'Change address', 'Track a parcel',
             'Cancel subscription', 'Update payment method', 'Book an appointment', 'Report an outage', 'Upgrade plan',
             'Billing question', 'Loyalty points', 'Warranty claim', 'Escalate to a specialist', 'Gift cards']
BANDS = [(200, '<200 (short)'), (1000, '200-999'), (3000, '1000-2999'), (6000, '3000-5999'), (10000, '6000-9999')]


def band(chars):
    return next((b for lim, b in BANDS if chars < lim), '10000+')


# Netomi users of Cortex (invented): (email name, sessions per weekday on a VA, arc over the 15 weeks)
NETOMIANS = [('avery.kim', 1.5, 'steady'), ('jordan.patel', 1.3, 'rising'), ('sam.okafor', 1.0, 'steady'),
             ('riley.chen', 1.2, 'fading'), ('morgan.diaz', 0.7, 'steady'), ('casey.novak', 0.6, 'rising'),
             ('jamie.lund', 0.4, 'steady'), ('drew.haddad', 0.35, 'fading')]
CUSTOMER_CORTEX = {'Atlas Help': 2.6, 'Harbor Chat': 1.2, 'Harbor IVR': 0.8, 'Pinecrest Chat': 0.7, 'Juniper Chat': 0.4,
                   'Bluebird Web': 0.3, 'Kestrel Chat': 0.3}


def poisson(r, lam):
    l, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= r.random()
        if p <= l:
            return k
        k += 1


def cortex_people(T, va_daily, last, run_id, rnd):
    """Cortex per person (docs/25, 27 Nov 2026): Netomi users by email, customer users counted, never named. Planted:
    Jordan Patel and Casey Novak rising (the running leaderboard changes hands), Riley Chen fading; Atlas Help mostly
    the customer's own users; Willow, Lakeside, Cedar and Summit quiet; Maple Voice not read. cortex_day (the account
    total the export also writes, user_type unknown, since CORTEX_FROM) and va_adoption's 30-day sessions are sums of
    these rows, so the three agree. Returns {VA: (sessions in the 30 days to `last`, last day used)}."""
    start = last - dt.timedelta(104)
    days = [start + dt.timedelta(n) for n in range(105)]
    per_va, per_acct_day = {}, {}
    vas = [v for v in sorted(va_daily) if v not in ('Lakeside Email', 'Cedar Ops Chat', 'Maple Voice')
           and va_daily[v][0] not in CORTEX_QUIET]
    for i, vname in enumerate(vas):
        acct = va_daily[vname][0]
        bot = uid('bot/' + vname)
        people = [NETOMIANS[i % len(NETOMIANS)], NETOMIANS[(i + 3) % len(NETOMIANS)]]
        for d in days:
            if d.weekday() >= 5:
                continue
            t = (d - start).days / 104
            rows = []
            for name, rate, arc in people:
                trend = {'steady': 1.0, 'rising': 0.25 + 1.5 * t, 'fading': 1.7 - 1.5 * t}[arc]
                n = poisson(rnd('cx', vname, name, d), rate * trend * 0.8)
                if n:
                    rows.append(('staff', f'{name}@netomi.com', n))
            n = poisson(rnd('cxc', vname, d), CUSTOMER_CORTEX.get(vname, 0.15))
            if n:
                rows.append(('customer', None, n))
            for ut, user, n in rows:
                r = rnd('cxe', vname, user, d)
                edits = int(round(n * r.uniform(0.4, 0.9)))
                T['cortex_user_day'].append(dict(day=d.isoformat(), account=acct, bot_id=bot, user_type=ut, user=user,
                                                 sessions=n, edits=edits, production_edits=int(round(edits * r.uniform(0.2, 0.6))),
                                                 run_id=run_id))
                per_acct_day[(acct, d)] = per_acct_day.get((acct, d), 0) + n
                if d > last - dt.timedelta(30):
                    s30, ld = per_va.get(vname, (0, None))
                    per_va[vname] = (s30 + n, max(ld or d, d))
    for acct in sorted({a for a, *_ in va_daily.values()}):
        d = CORTEX_FROM
        while d <= last:
            # the account total, one row per account and day, 'unknown' (the export's cortex_day): 0 on a day read with none
            T['cortex_day'].append(dict(day=d.isoformat(), account=acct, user_type='unknown',
                                        authoring_sessions=per_acct_day.get((acct, d), 0), run_id=run_id))
            d += dt.timedelta(1)
    return per_va


def adoption(T, va_daily, last, run_id, rnd, cortex):
    """The Adoption detail tables as the export writes them since 27 Nov 2026 (docs/25): newest read only.
    Planted (docs/04 section 9):
      Harbor Chat       every one of the six features adopted (the model customer)
      Northwind Chat    'Gift cards' live but idle; recipes built, none in production
      Pinecrest Chat    calibration lapsed (last run 50 days ago); two playbooks over 10,000 characters
      Bluebird Web      test runs but Behavior Validation off (partly adopted)
      Summit NCW        no Explorer question; Cortex none recorded
      Maple Voice       Cortex and Explorer not read (NULL: Not reported yet)
      Willow Chat       V8, nothing else adopted, executions falling to a handful
      Lakeside Email, Cedar Ops Chat   below V8: no V8 playbooks, everything else reads 0
      Atlas Help        a customer-built playbook estate (most playbooks created by the customer's own domain)"""
    w_end, w_start = last, last - dt.timedelta(30)
    v7 = {'Lakeside Email', 'Cedar Ops Chat'}
    for vname, (acct, vch, ex, rows) in sorted(va_daily.items()):
        bot = uid('bot/' + vname)
        r = rnd('adopt', vname)
        conv31 = sum((rows.get(last - dt.timedelta(n), (0,))[0] or 0) for n in range(31))
        current = vname not in v7
        domain = acct.split()[0].lower() + '.example'
        books = []
        if current:
            n_books = 3 + r.randint(0, 9) + (4 if vname == 'Harbor Chat' else 0)
            names = r.sample(PLAYBOOKS[:-1], min(n_books, len(PLAYBOOKS) - 1)) + (['Gift cards'] if vname == 'Northwind Chat' else [])
            for i, name in enumerate(names):
                rb = rnd('pb', vname, name)
                chars = int(rb.lognormvariate(7.6, 0.9))
                if vname == 'Pinecrest Chat' and i < 2:
                    chars = 10400 + 2600 * i
                execs = 0 if name == 'Gift cards' else int(conv31 * rb.uniform(0.01, 0.09) * (0.05 if vname == 'Willow Chat' else 1))
                customer_built = rb.random() < (0.8 if vname == 'Atlas Help' else 0.25)
                books.append(dict(name=name, chars=chars, tools=rb.randint(0, 9), trigger=rb.randint(40, 260), execs=execs,
                                  creator=domain if customer_built else 'netomi.com'))
        for i, b in enumerate(books):
            T['playbook_window'].append(dict(
                as_of=w_end.isoformat(), account=acct, bot_id=bot, va=vname, task_id=f'syn-{uid("task/" + vname + b["name"])[:8]}',
                playbook=f'[SYNTHETIC] {b["name"]}', instruction_chars=b['chars'], tools=b['tools'], trigger_chars=b['trigger'],
                length_band=band(b['chars']), counts_as_v8=True, executions=b['execs'], idle=b['execs'] == 0,
                window_start=w_start.isoformat(), window_end=w_end.isoformat(), creator_domain=b['creator'], run_id=run_id))
        execs = sum(b['execs'] for b in books)
        convs = int(execs * r.uniform(0.82, 0.95))
        hand = int(convs * (0.34 if vname == 'Willow Chat' else r.uniform(0.06, 0.22)))
        last_exec = max([w_end - dt.timedelta(r.randint(0, 2))] if execs else [None], key=lambda x: x or dt.date.min)
        full = vname == 'Harbor Chat'
        not_read = vname == 'Maple Voice'
        cal_runs = 0 if not current or vname == 'Willow Chat' else (r.randint(2, 6) if full else r.randint(0, 3))
        cal_last = None if not cal_runs else (w_end - dt.timedelta(50 if vname == 'Pinecrest Chat' else r.randint(3, 25)))
        tests = 0 if not current or vname == 'Willow Chat' else (r.randint(20, 80) if full or vname == 'Bluebird Web' else r.randint(0, 15))
        validation = 'enabled' if full else 'off' if vname == 'Bluebird Web' else (None if not current else r.choice(['enabled', 'off', None]))
        recipes = 0 if not current or vname == 'Willow Chat' else r.randint(1, 8) + (6 if full else 0)
        rec_prod = 0 if vname == 'Northwind Chat' else (recipes if full else r.randint(0, recipes))
        actions = 0 if not rec_prod else r.randint(1, rec_prod * 3)
        mcp = ['crm', 'orders', 'ticketing', 'knowledge base']
        cx = cortex.get(vname, (0, None))
        cortex_n = None if not_read else cx[0]
        explorer = None if not_read else (0 if vname in ('Summit NCW', 'Willow Chat') or not current else r.randint(1, 40))
        T['va_adoption'].append(dict(
            as_of=w_end.isoformat(), account=acct, bot_id=bot, va=vname, region='US',
            engine_version='V7.4' if vname == 'Lakeside Email' else 'V7.9' if vname == 'Cedar Ops Chat' else 'V8.3',
            engine_major=7 if not current else 8, playbooks_live=len(books), v8_playbooks=len(books) if current else 0,
            legacy_intents=r.randint(25, 60) if not current else r.randint(0, 20),
            window_start=w_start.isoformat(), window_end=w_end.isoformat(), executions=execs, conversations=convs, handoffs=hand,
            playbooks_executed=sum(1 for b in books if b['execs']), last_execution=last_exec and last_exec.isoformat(),
            idle_playbooks=sum(1 for b in books if not b['execs']),
            calibration_runs=cal_runs, calibration_completed=max(0, cal_runs - r.randint(0, 1)) if cal_runs else 0,
            calibration_last=cal_last and cal_last.isoformat(), behavior_validation=validation,
            test_conversations=tests * r.randint(3, 9) if tests else 0, test_days=min(31, tests // 3) if tests else 0,
            test_suites=r.randint(1, 4) if tests else 0, test_runs=tests, test_last=(w_end - dt.timedelta(r.randint(0, 9))).isoformat() if tests else None,
            recipes=recipes, recipes_production=rec_prod, recipe_actions=actions,
            mcp_live=r.randint(0, 2) + (2 if full else 0) if current else 0, mcp_not_live=r.randint(0, 1),
            mcp_names=', '.join(r.sample(mcp, 2)) if current else '',
            supervisory_live=r.randint(0, 3) if current else 0, supervisory_default=r.randint(0, 2),
            supervisory_names='tone, escalation' if current else '',
            cortex_sessions_30d=cortex_n, cortex_last=cx[1] and cx[1].isoformat() if cortex_n else None,
            explorer_questions_30d=explorer, explorer_users_30d=None if explorer is None else (r.randint(1, 6) if explorer else 0),
            explorer_last=None if not explorer else (w_end - dt.timedelta(r.randint(0, 10))).isoformat(),
            ep_on=None if ep_env(vname, 7) is None else int(ep_env(vname, 7) != 'STATIC_ENV'), run_id=run_id))
        for feature, amount, unit, ut, last_day in (
                ('V8 playbooks', execs if current else None, 'executions', 'customer', last_exec),
                ('Analytics assistant', explorer, 'questions', 'customer', None),
                ('Authoring tool', cortex_n, 'sessions', 'unknown', None)):
            T['feature_window'].append(dict(
                as_of=w_end.isoformat(), account=acct, bot_id=bot, feature=feature, user_type=ut,
                window_start=w_start.isoformat(), window_end=w_end.isoformat(), amount=amount, unit=unit,
                last_day=last_day and last_day.isoformat(), run_id=run_id))


def forecast_row(acct, skey, pool, start, end, last, used, last30, billed, run_id):
    """the straight-line forecast the real pipeline uses: last-30-day rate, horizon = earlier of contract end and M+3 month end"""
    rate = last30 / 30.0
    elapsed = (last - start).days + 1
    avg = used / elapsed if elapsed else 0
    m = last.month + 3; y = last.year + (m - 1) // 12; m = (m - 1) % 12 + 1
    m3 = dt.date(y + (m // 12), m % 12 + 1, 1) - dt.timedelta(1)
    hor = min(end, m3)
    f3 = round(used + rate * (hor - last).days)
    flags, cross, exhaust = [], None, None
    if elapsed < 60:
        flags.append(f'Early term: only {elapsed} days of history')
    if avg > 0 and abs(rate - avg) / avg > 0.5:
        flags.append(f'Step change: last-30-day rate is {rate / avg * 100:.0f}% of the term average')
    if used > billed:
        flags.append('Already above billed')
    elif rate > 0:
        to_bn = (billed - used) / rate
        if to_bn <= 36500:
            exhaust = last + dt.timedelta(days=math.floor(to_bn))
            if exhaust <= end:
                cross = exhaust
                flags.append(f'Projected to exceed billed by {exhaust.isoformat()}')
    return dict(account=acct, series_key=skey, pool_id=pool, start_date=start.isoformat(), end_date=end.isoformat(),
                horizon=hor.isoformat(), rate_per_day=rate, avg_per_day=avg, forecast_m3=f3, billed=billed,
                consumed_engaged=used, elapsed_days=elapsed, cross_date=cross.isoformat() if cross else None,
                exhaust_date=exhaust.isoformat() if exhaust else None, flags=flags, run_id=run_id)


if __name__ == '__main__':
    main()
