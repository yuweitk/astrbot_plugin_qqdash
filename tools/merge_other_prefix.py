"""【已废弃】把 usage.json 里「其它:xxx」的历史键合并到「关键词:xxx」。

注意：关键词统计路径已从插件中移除（无前缀普通消息不再统计）。
本脚本只用于整理改造前的历史数据，不再有新数据产生，
运行前请确认确实需要这种合并；日常不需要执行。


规则：
- 目标键已存在时，total/days/users/hours/weekdays/groups/channels 逐项累加，
  first_at 取更早，last_at 取更晚；
- 目标不存在时直接改名；
- 写回前备份原文件。
用法：python tools/merge_other_prefix.py [--dry]
"""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

USAGE = Path(__file__).resolve().parent.parent / "data" / "usage.json"
PREFIX_FROM = "其它:"
PREFIX_TO = "关键词:"
SUM_FIELDS = ("days", "users", "hours", "weekdays", "groups", "channels")


def _merge(dst: dict, src: dict) -> dict:
    out = dict(dst)
    out["total"] = int(dst.get("total", 0)) + int(src.get("total", 0))
    for f in SUM_FIELDS:
        a = dict(dst.get(f) or {})
        for k, v in (src.get(f) or {}).items():
            try:
                a[k] = a.get(k, 0) + int(v)
            except (TypeError, ValueError):
                a.setdefault(k, v)
        out[f] = a
    fa = [x for x in (dst.get("first_at"), src.get("first_at")) if x]
    la = [x for x in (dst.get("last_at"), src.get("last_at")) if x]
    if fa:
        out["first_at"] = min(fa)
    if la:
        out["last_at"] = max(la)
    return out


def main() -> None:
    dry = "--dry" in sys.argv
    if not USAGE.exists():
        print(f"未找到 {USAGE}")
        return
    data = json.loads(USAGE.read_text(encoding="utf-8"))
    moved = []
    for key in [k for k in data if k.startswith(PREFIX_FROM)]:
        name = key[len(PREFIX_FROM):]
        target = f"{PREFIX_TO}{name}"
        src = data[key]
        if target in data:
            data[target] = _merge(data[target], src)
        else:
            data[target] = src
        data.pop(key, None)
        moved.append((key, target, src.get("total", 0)))

    if not moved:
        print("没有需要合并的「其它:」键")
        return
    for old, new, cnt in moved:
        print(f"  {old}  ->  {new}   ({cnt} 次)")
    if dry:
        print("\n[dry] 未写入")
        return
    backup = USAGE.with_suffix(f".json.bak.{int(time.time())}")
    shutil.copy2(USAGE, backup)
    USAGE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n已写入，备份：{backup.name}")


if __name__ == "__main__":
    main()
