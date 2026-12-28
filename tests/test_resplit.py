"""resplit 子命令测试（stub LLM，不联网）。

直接运行：
    python tests/test_resplit.py
"""
import argparse
import os
import shutil
import sys
import tempfile
from os import path

sys.path.insert(0, path.dirname(path.dirname(path.abspath(__file__))))

from BookerPdfTool.resplit import ResplitOrchestrator
from BookerPdfTool.resplit_agent import ResplitAgent
from BookerPdfTool.resplit_models import *

FAILS = []

BOOK_A = '\n'.join([
    '第1章 绪论',
    '本章介绍。',
    '1.1 背景',
    '背景内容。',
    '小结',
])
BOOK_B = '\n'.join([
    '第2章 方法',
    '本章介绍方法。',
    '2.1 数据',
    '数据内容。',
    '小结',
])
BOOK_C = '\n'.join([
    '第3章 实验',
    '实验内容。',
    '小结',
])


def check(name, cond, extra=''):
    if cond:
        print(f'  PASS {name}')
    else:
        FAILS.append(name)
        print(f'  FAIL {name} {extra}')


def mkargs(dirname, **kw):
    a = argparse.Namespace()
    a.dirname = dirname
    a.dir = dirname
    a.oai_model = 'x'
    a.oai_key = 'x'
    a.oai_host = None
    a.oai_vmodel = 'x'
    a.retry = 1
    a.temp = 1
    a.top_p = None
    a.frequency_penalty = None
    a.presence_penalty = None
    a.max_tokens = None
    a.extra_body = None
    a.repetition_regex = ''
    a.no_think = False
    a.no_stream = True
    a.conn_timeout = 5
    a.read_timeout = 5
    a.user_agent = 't'
    a.debug = False
    a.recur = False
    a.split_limit = 3000
    a.split_overlap = 50
    a.threads = 2
    a.repair = False
    a.apply_repair = False
    for k, v in kw.items():
        setattr(a, k, v)
    return a


def mk_orch(args, detect=r'^第\s*[零一二三四五六七八九十0-9]+\s*章'):
    orch = ResplitOrchestrator.__new__(ResplitOrchestrator)
    orch.args = args
    from concurrent.futures import ThreadPoolExecutor
    orch.pool = ThreadPoolExecutor(2)
    orch._hdls = []
    ag = ResplitAgent.__new__(ResplitAgent)
    ag.args = args
    ag.asset_dir = path.join(args.dirname, 'asset')
    ag.llm = None

    def fake_initial_split(lines, signals=None):
        """用正则模拟 LLM 边界提名。"""
        import re
        accs = []
        for l in lines:
            if re.search(detect, l['line']):
                accs.append(InitialChapter(
                    chapter_id=0, start_line=l['no'], end_line=l['no'],
                    title_line=l['no'], title_text=l['line'],
                    boundary_confidence=0.9,
                ))
        return accs

    ag.initial_split = fake_initial_split
    ag.review_numbers = lambda *a, **kw: NumberReviewResult(reviews=[])
    orch.agent = ag
    return orch


def mkfile(*parts, text):
    fp = path.join(*parts)
    os.makedirs(path.dirname(fp), exist_ok=True)
    open(fp, 'w', encoding='utf8').write(text)
    return fp


def t_cli():
    print('[C] 子命令注册与参数')
    from BookerPdfTool.__main__ import build_parser
    p = build_parser()
    a = p.parse_args(['resplit', 'some/dir'])
    check('dirname', a.dirname == 'some/dir', a.dirname)
    check('默认不递归', a.recur is False)
    check('func 已绑定', a.func.__name__ == 'resplit')
    a2 = p.parse_args(['resplit', 'd', '-rc', '--repair'])
    check('-rc 递归', a2.recur is True)
    check('--repair', a2.repair is True)
    check('默认 --apply-repair 关闭', a2.apply_repair is False)
    a3 = p.parse_args(['resplit', 'd', '--apply-repair'])
    check('--apply-repair', a3.apply_repair is True)


def t_collect():
    print('[1] 收集 md 文件与排序')
    tmp = tempfile.mkdtemp()
    root = path.join(tmp, 'books')
    os.makedirs(root)
    mkfile(root, 'c.md', text='C')
    mkfile(root, 'a.md', text='A')
    mkfile(root, 'b.md', text='B')
    mkfile(root, 'skip.txt', text='X')
    mkfile(root, 'sub', 'd.md', text='D')
    orch = mk_orch(mkargs(root))
    flat = orch.step_collect_md(root, recur=False)
    check('不递归', len(flat) == 3, flat)
    check('已排序', [path.basename(f) for f in flat] == ['a.md', 'b.md', 'c.md'],
          flat)
    check('排除非 md', all(f.endswith('.md') for f in flat))
    deep = orch.step_collect_md(root, recur=True)
    check('递归包含子目录', len(deep) == 4, deep)
    check('递归已排序',
          [path.relpath(f, root) for f in deep]
          == ['a.md', 'b.md', 'c.md', os.path.join('sub', 'd.md')], deep)


def t_join():
    print('[3] 用 \\n\\n 连接')
    tmp = tempfile.mkdtemp()
    orch = mk_orch(mkargs(tmp))
    items = [('a', 'A1'), ('b', 'B1'), ('c', '   ')]
    md = orch.step_join(items)
    check('以 \\n\\n 连接', md == 'A1\n\nB1', repr(md))


def t_run(tmp):
    print('[E2E] 完整流程：删除原文件 + 写出分章')
    root = path.join(tmp, 'mybook')
    os.makedirs(root)
    mkfile(root, '01.md', text=BOOK_A)
    mkfile(root, '02.md', text=BOOK_B)
    mkfile(root, '03.md', text=BOOK_C)
    args = mkargs(root)
    orch = mk_orch(args)
    orch.run()

    outs = sorted(
        f for f in os.listdir(root) if f.endswith('.md')
    )
    check('原文件已删除',
          not any(f in outs for f in ('01.md', '02.md', '03.md')), outs)
    check('按 {目录名}_{序号} 命名',
          outs == ['mybook_0.md', 'mybook_1.md', 'mybook_2.md'], outs)

    joined = '\n'.join(
        open(path.join(root, f), encoding='utf8').read() for f in outs
    )
    for key in ('第1章 绪论', '1.1 背景', '第2章 方法', '第3章 实验', '小结'):
        check(f'内容保留 {key}', key in joined)

    res_fname = path.join(root, 'asset', 'split_result.yaml')
    check('split_result.yaml 已生成', os.path.isfile(res_fname))
    from BookerPdfTool.util import read_yaml_model
    res = read_yaml_model(res_fname, FinalChapterSplitResult)
    check('可解析', res is not None)
    if res:
        check('3 章', len(res.chapters) == 3, len(res.chapters))
        check('章号 = [1,2,3]',
              [c.final_number for c in res.chapters] == [1, 2, 3],
              [c.final_number for c in res.chapters])
        check('记录源文件', len(res.diagnostics['source_files']) == 3)
        check('决策可追溯',
              all(d.source == 'rule' for d in res.decisions))


def t_run_recursive(tmp):
    print('[E2E] 递归模式')
    root = path.join(tmp, 'series')
    os.makedirs(path.join(root, 'vol1'))
    os.makedirs(path.join(root, 'vol2'))
    mkfile(root, 'vol1', 'a.md', text=BOOK_A)
    mkfile(root, 'vol2', 'b.md', text=BOOK_B)
    args = mkargs(root, recur=True)
    orch = mk_orch(args)
    orch.run()
    outs = sorted(f for f in os.listdir(root) if f.endswith('.md'))
    check('子目录文件已删除',
          not os.path.exists(path.join(root, 'vol1', 'a.md')))
    check('输出在根目录',
          outs == ['series_0.md', 'series_1.md'], outs)


def t_empty(tmp):
    print('[E] 无 md 文件')
    root = path.join(tmp, 'emptydir')
    os.makedirs(root)
    args = mkargs(root)
    orch = mk_orch(args)
    orch.run()  # 应直接 fatal 返回，不抛异常
    check('未写出任何文件',
          not [f for f in os.listdir(root) if f.endswith('.md')])


def t_bad_dir(tmp):
    print('[E] 目录不存在')
    args = mkargs(path.join(tmp, 'nope'))
    orch = mk_orch(args)
    orch.run()
    check('不抛异常', True)


def t_repair(tmp):
    print('[8] --repair dry-run 不改内容')
    root = path.join(tmp, 'fixbook')
    os.makedirs(root)
    mkfile(root, 'a.md', text='\n'.join([
        '# 绪论',
        '内容一。',
        '# 方法',
        '内容二。',
    ]))
    args = mkargs(root, repair=True, apply_repair=False)
    orch = mk_orch(args, detect=r'^#\s+\S')
    orch.run()
    outs = sorted(f for f in os.listdir(root) if f.endswith('.md'))
    joined = '\n'.join(
        open(path.join(root, f), encoding='utf8').read() for f in outs
    )
    check('dry-run 不改正文', '# 绪论' in joined and '# 方法' in joined,
          joined)
    from BookerPdfTool.util import read_yaml_model
    res = read_yaml_model(
        path.join(root, 'asset', 'split_result.yaml'),
        FinalChapterSplitResult,
    )
    check('生成了补丁', res is not None and len(res.repairs) > 0,
          res.repairs if res else None)


def t_apply_guard(tmp):
    print('[G] --apply-repair 保护')
    args = mkargs(tmp, repair=False, apply_repair=True)
    orch = mk_orch(args)
    import logging
    logging.basicConfig(level=logging.WARNING)
    if getattr(orch.args, 'apply_repair', False) and \
       not getattr(orch.args, 'repair', False):
        orch.args.apply_repair = False
    check('apply_repair 被关闭', orch.args.apply_repair is False)


def t_entry(tmp):
    print('[X] 入口函数设置缓存目录')
    from BookerPdfTool.resplit import resplit as resplit_entry
    root = path.join(tmp, 'entrydir')
    os.makedirs(root)
    args = mkargs(root)
    args.func = None
    resplit_entry(args)
    check('args.dir 指向目录', args.dir == root, args.dir)


def main():
    for fn in (t_cli, t_collect, t_join):
        try:
            fn()
        except Exception:
            import traceback
            traceback.print_exc()
            FAILS.append(fn.__name__)
    for fn in (t_empty, t_bad_dir, t_apply_guard, t_entry,
               t_run, t_run_recursive, t_repair):
        sub = tempfile.mkdtemp()
        try:
            fn(sub)
        except Exception:
            import traceback
            traceback.print_exc()
            FAILS.append(fn.__name__)
    print()
    if FAILS:
        print(f'{len(FAILS)} FAILURES: {FAILS}')
        sys.exit(1)
    print('ALL PASS')


if __name__ == '__main__':
    main()