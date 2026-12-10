"""La CLI debe fijar el instante de descarga antes de simular velas cerradas."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from protoradar.__main__ import main
from protoradar.config import Config, ConfigError
from tests.scenarios import STEP, flat, klines


class CommandLineTests(unittest.TestCase):
    def test_backtest_excludes_open_downloaded_candle_and_uses_contract_tick(self):
        now = 1_800_000_000_000
        rows = klines(flat(301), now + STEP)
        class Client:
            def __init__(self, *args):
                pass
            def sync_time(self):
                return 0
            def now_ms(self):
                return now
            def clock(self):
                return now / 1000
            def close(self):
                pass
            def get(self, path, **kwargs):
                if path == '/fapi/v1/exchangeInfo':
                    return {'symbols': [dict(symbol='TESTUSDT', contractType='PERPETUAL', quoteAsset='USDT',
                                              filters=[dict(filterType='PRICE_FILTER', tickSize='0.01')])]}
                if path == '/fapi/v1/klines':
                    return rows
                raise AssertionError(path)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(db_path=str(Path(tmp) / 'test.sqlite'))
            out = io.StringIO()
            with patch('protoradar.__main__.load_env_file'), patch('protoradar.__main__.Config.from_env', return_value=cfg), \
                    patch('protoradar.__main__.BinanceClient', Client), \
                    patch('protoradar.__main__.run_backtest', return_value={'trades': 0}) as run, \
                    contextlib.redirect_stdout(out):
                self.assertEqual(main(['--backtest', 'TESTUSDT']), 0)
            used = run.call_args.args[0]
            self.assertEqual(len(used), 300)
            self.assertTrue(all(int(k[6]) < now for k in used))
            self.assertEqual(run.call_args.kwargs['tick'], .01)
            self.assertEqual(json.loads(out.getvalue())['excluded_open_candles'], 1)

    def test_bad_quoted_env_reports_config_error_without_traceback(self):
        err = io.StringIO()
        with patch('protoradar.__main__.load_env_file', side_effect=ConfigError('PORT: comillas sin cerrar')), \
                contextlib.redirect_stderr(err):
            self.assertEqual(main(['--check']), 2)
        self.assertIn('Configuración inválida', err.getvalue())
        self.assertNotIn('Traceback', err.getvalue())


if __name__ == '__main__':
    unittest.main()
