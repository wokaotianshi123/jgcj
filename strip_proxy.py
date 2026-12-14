#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
strip_proxy.py —— 清除历史数据中的代理前缀（一次性/幂等清洗工具）

把仓库里已有的 maqu.txt / maqu1.txt / pq.txt 以及各平台 JSON 中残留的
    https://cfkua.wokaotianshi.eu.org/
前缀直接剥掉，变成源站真实地址：
    https://cfkua.wokaotianshi.eu.org/https://hhzyapi.com/api.php/provide/vod/at/xml
 -> https://hhzyapi.com/api.php/provide/vod/at/xml

用法：
    python strip_proxy.py            # 清洗当前目录下的 txt/json
    python strip_proxy.py --dry-run  # 只统计不写回
"""
import pathlib
import re
import sys

PROXY_RE = re.compile(r'https?://cfkua\.wokaotianshi\.eu\.org/+', re.I)
# 双斜杠兜底（剥掉代理后偶尔出现的 https://host//api.php）
DOUBLE_SLASH_RE = re.compile(r'(https?://[^/\s"\']+)//+(?=[^\s"\'])', re.I)
TARGETS = sorted(
    [*pathlib.Path('.').glob('*.json'), *pathlib.Path('.').glob('*.txt')])


def clean(text):
    return DOUBLE_SLASH_RE.sub(r'\1/', PROXY_RE.sub('', text))


def main():
    dry = '--dry-run' in sys.argv
    total = 0
    for path in TARGETS:
        raw = path.read_text(encoding='utf-8', errors='surrogateescape')
        hits = len(PROXY_RE.findall(raw))
        if not hits:
            print(f'[跳过] {path}: 无代理前缀')
            continue
        new = clean(raw)
        print(f'[清洗] {path}: 命中 {hits} 处 -> {"未写回(dry-run)" if dry else "已写回"}')
        total += hits
        if not dry:
            path.write_text(new, encoding='utf-8', errors='surrogateescape')
    print(f'\n[完成] 共清除 {total} 处代理前缀。' if total else '\n[完成] 没有需要清洗的文件。')


if __name__ == '__main__':
    main()
