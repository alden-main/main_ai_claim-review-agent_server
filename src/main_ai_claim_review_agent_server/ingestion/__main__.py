"""설정 파일 또는 기존 명령행 방식으로 수집 작업을 실행한다."""

import argparse
import sys
from pathlib import Path

from . import cli, config


def main() -> None:
    """명령행을 설정 파일 실행 또는 기존 작업 명령으로 전달한다."""
    arguments = sys.argv[1:]
    if '--config' not in arguments and not any(arg.startswith('--config=') for arg in arguments):
        cli.main(arguments)
        return
    parser = argparse.ArgumentParser(description='TOML 설정 파일로 수집 작업 실행')
    parser.add_argument('--config', type=Path, required=True, help='작업 설정 TOML 파일')
    args = parser.parse_args(arguments)
    try:
        config.main(args.config)
    except (ValueError, OSError) as exc:
        parser.exit(1, f'설정 오류: {exc}\n')


if __name__ == '__main__':
    main()
