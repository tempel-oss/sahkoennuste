"""Isolated research: read-only source, no raw-data or model uploads."""
from pathlib import Path
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import numpy as np
import pandas as pd
import residual_reference as model


def hourly_actuals(prices):
    p = prices.copy()
    for c in ['valid_time', 'end_time', 'issue_time']:
        p[c] = pd.to_datetime(p[c], utc=True, errors='coerce')
    p['price_eur_mwh'] = pd.to_numeric(p.price_eur_mwh, errors='coerce')
    p = p.dropna(subset=['valid_time', 'end_time', 'issue_time', 'price_eur_mwh'])
    p['hour'] = p.valid_time.dt.floor('h')
    rows = []
    for (_, hour), g in p.groupby(['run_id', 'hour']):
        g = g.sort_values('valid_time')
        end = hour + pd.Timedelta(hours=1)
        if g.valid_time.iloc[0] != hour or g.end_time.iloc[-1] != end:
            continue
        if not (g.valid_time.iloc[1:].reset_index(drop=True) == g.end_time.iloc[:-1].reset_index(drop=True)).all():
            continue
        seconds = (g.end_time - g.valid_time).dt.total_seconds()
        if (seconds <= 0).any() or seconds.sum() != 3600:
            continue
        rows.append(dict(target_time=hour, actual_eur_mwh=float(np.average(g.price_eur_mwh, weights=seconds)),
                         actual_available_at=max(end, g.issue_time.max())))
    if not rows:
        raise RuntimeError('No complete hourly actual prices')
    # First complete published snapshot; no later revisions leak into earlier fits.
    return pd.DataFrame(rows).sort_values('actual_available_at').drop_duplicates('target_time')


def research(db_path, work, strict_availability=True, as_of=None):
    as_of = pd.Timestamp.now(tz='UTC') if as_of is None else as_of
    with contextlib.closing(sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True)) as con:
        columns = {r[1] for r in con.execute('PRAGMA table_info(price_forecast_runs)')}
        slots = ', r.issue_slot, r.issue_slot_source' if 'issue_slot_source' in columns else ''
        forecasts = pd.read_sql_query(f'''SELECT f.*, r.issue_time{slots}
            FROM price_forecasts_hourly f JOIN price_forecast_runs r
            ON r.forecast_run_id=f.forecast_run_id
            WHERE r.model_name='fundamental_baseline' AND r.model_version='0.7.1' ''', con)
        prices = pd.read_sql_query('''SELECT mp.run_id, mp.valid_time, mp.end_time,
            mp.price_eur_mwh, pr.issue_time FROM market_prices mp
            JOIN price_runs pr ON pr.run_id=mp.run_id WHERE mp.area='FI' ''', con)
        score_count = con.execute('SELECT count(*) FROM price_forecast_scores').fetchone()[0]
        unique_scores = con.execute('SELECT count(*) FROM (SELECT DISTINCT forecast_run_id,target_time FROM price_forecast_scores)').fetchone()[0]
    for c in ['target_time', 'issue_time']:
        forecasts[c] = pd.to_datetime(forecasts[c], utc=True, errors='coerce')
    assert not forecasts.duplicated(['forecast_run_id', 'target_time']).any()
    hours = hourly_actuals(prices)
    hours = hours[hours.actual_available_at <= as_of]
    merged = forecasts.merge(hours, on='target_time', validate='many_to_one')
    merged = merged[merged.target_time > merged.issue_time].copy()
    # Only numeric model features plus required identifiers remain in the temporary matrix.
    cols = list(dict.fromkeys(model.REQUIRED + [c for c in model.BASE_FEATURES + ['issue_slot', 'issue_slot_source'] if c in merged]))
    matrix = work / 'matrix.csv'
    merged[cols].to_csv(matrix, index=False)
    df = model._load_matrix(matrix)
    df = df.merge(hours[['target_time', 'actual_available_at']], on='target_time', validate='many_to_one')
    runs = df[['forecast_run_id', 'issue_time']].drop_duplicates()
    blocks = model._fold_blocks(runs, 5, 8)
    parts, reports = [], []
    for i, block in enumerate(blocks, 1):
        test = df[df.forecast_run_id.isin(block.forecast_run_id)].copy()
        start = test.issue_time.min()
        train = df[(df.issue_time < start) & (df.target_time < start)]
        if strict_availability:
            train = train[train.actual_available_at < start]
        report = dict(fold=i, train_rows=len(train), train_runs=int(train.forecast_run_id.nunique()),
                      test_rows=len(test), test_runs=int(test.forecast_run_id.nunique()),
                      unique_test_hours=int(test.target_time.nunique()),
                      issue_start=start.isoformat(), issue_end=test.issue_time.max().isoformat())
        if len(train) < 200 or train.forecast_run_id.nunique() < 5:
            report['status'] = 'insufficient_training_data'
        else:
            pipe = model._make_pipeline()
            pipe.fit(train[model.BASE_FEATURES], train.residual_target_eur_mwh)
            test['challenger_p50_eur_mwh'] = test.p50_eur_mwh + pipe.predict(test[model.BASE_FEATURES])
            assert np.isfinite(test.challenger_p50_eur_mwh).all()
            report['status'] = 'evaluated'
            report['metrics'] = model._comparison(test.actual_eur_mwh, test.p50_eur_mwh, test.challenger_p50_eur_mwh)
            parts.append(test)
        reports.append(report)
    result = dict(status='research_only', source_score_rows=int(score_count),
                  source_unique_scored_pairs=int(unique_scores), training_rows=len(df),
                  training_runs=int(df.forecast_run_id.nunique()), unique_target_hours=int(df.target_time.nunique()),
                  first_issue=df.issue_time.min().isoformat(), last_issue=df.issue_time.max().isoformat(),
                  hourly_target_policy='duration-weighted complete hour; first complete snapshot',
                  purge=('earlier issue and target; complete actual available before test issue' if strict_availability else 'earlier issue and target only; diagnostic comparison'), folds=reports)
    if parts:
        oof = pd.concat(parts, ignore_index=True)
        assert not oof.duplicated(['forecast_run_id', 'target_time']).any()
        overall, horizon, slot = model._group_reports(oof)
        result.update(overall=overall, by_horizon=horizon, by_slot=slot,
                      evaluated_unique_hours=int(oof.target_time.nunique()))
        if os.environ.get('COMPARE_PURGE') == '1' and strict_availability:
            audit = oof.copy()
            audit['issue_day'] = audit.issue_time.dt.tz_convert('Europe/Helsinki').dt.strftime('%Y-%m-%d')
            audit['champion_error'] = audit.p50_eur_mwh - audit.actual_eur_mwh
            audit['challenger_error'] = audit.challenger_p50_eur_mwh - audit.actual_eur_mwh
            audit['correction'] = audit.challenger_p50_eur_mwh - audit.p50_eur_mwh
            def group_audit(frame, key):
                rows = []
                for value, g in frame.groupby(key):
                    rows.append(dict(group=str(value), n=len(g),
                        actual_mean=float(g.actual_eur_mwh.mean()),
                        champion_mean=float(g.p50_eur_mwh.mean()),
                        correction_mean=float(g.correction.mean()),
                        metrics=model._comparison(g.actual_eur_mwh, g.p50_eur_mwh, g.challenger_p50_eur_mwh)))
                return rows
            if len(blocks) >= 4:
                fourth = audit[audit.forecast_run_id.isin(blocks[3].forecast_run_id)]
                result['fold4_audit'] = {key: group_audit(fourth, key) for key in ('issue_day', 'horizon_days', 'issue_slot')}
            result['dataset_audit'] = dict(
                duplicate_pairs=int(df.duplicated(['forecast_run_id','target_time']).sum()),
                runs=[dict(run_id=str(k), issue_time=g.issue_time.min().isoformat(), rows=len(g))
                      for k,g in df.groupby('forecast_run_id')],
                feature_missing={c:int(df[c].isna().sum()) for c in model.BASE_FEATURES},
                actual_mean=float(df.actual_eur_mwh.mean()))
            export = os.environ.get('AUDIT_EXPORT_DIR')
            if export:
                dest = Path(export)
                dest.mkdir(parents=True, exist_ok=True)
                df.to_csv(dest / 'cloud_training_matrix.csv', index=False)
                audit.to_csv(dest / 'cloud_oof_predictions.csv', index=False)
        model._fit_final(df, work)
        result['final_fit'] = 'completed; temporary model only, not published'
    else:
        result['status'] = 'insufficient_evaluation_data'
    return result


if __name__ == '__main__':
    source = Path('data/electricity_forecaster.sqlite3').resolve()
    if not os.environ.get('MATCHED_CACHE', '').startswith('forecast-db-'):
        raise SystemExit('Forecast cache not restored')
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        copy = work / 'research.sqlite3'
        with contextlib.closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src:
            with contextlib.closing(sqlite3.connect(copy)) as dst:
                src.backup(dst)
        with contextlib.redirect_stdout(io.StringIO()):
            as_of = pd.Timestamp.now(tz='UTC')
            result = research(copy, work, as_of=as_of)
            if os.environ.get('COMPARE_PURGE') == '1':
                diagnostic = research(copy, work, strict_availability=False, as_of=as_of)
                result['purge_comparison'] = {k: diagnostic[k] for k in ('status', 'folds', 'overall', 'by_horizon', 'by_slot', 'purge') if k in diagnostic}
        print('BEGIN_RESEARCH_SUMMARY')
        print(json.dumps(result, indent=2, allow_nan=False))
        print('END_RESEARCH_SUMMARY')
