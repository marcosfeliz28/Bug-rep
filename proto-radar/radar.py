"""Lanzador compatible con la versión 2.0: `python radar.py`."""
import sys

if sys.version_info < (3, 10):
    sys.exit('PROTO SHORT RADAR requiere Python 3.10 o superior.')

from protoradar.__main__ import main

if __name__ == '__main__':
    sys.exit(main())
