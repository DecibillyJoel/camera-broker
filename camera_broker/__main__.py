import argparse
import logging
import signal
import threading

from .config import Config


def main():
    parser = argparse.ArgumentParser(description='C200 camera broker')
    parser.add_argument('--config', default='/etc/camera-broker/config.toml')
    parser.add_argument('--check-config', action='store_true',
                        help='Validate configuration without opening any device')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
    try:
        config = Config.load(args.config)
        if args.check_config:
            print('Configuration is valid (hardware and module not probed).')
            return 0
        stop = threading.Event()
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, lambda *_: stop.set())
        from .service import run
        run(config, stop)
        return 0
    except Exception:
        logging.exception('Camera broker failed')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())