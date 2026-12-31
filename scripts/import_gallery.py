"""从 prompt-gallery/site 的静态索引及分片原子构建本 Bot 的只读词库。"""

import argparse
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from core.gallery_import import build, read_site

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", type=Path)
    parser.add_argument("data_dir", type=Path)
    args = parser.parse_args()
    print(build(read_site(args.site), args.data_dir))
