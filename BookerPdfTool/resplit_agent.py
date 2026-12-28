import shutil
import logging
import re
from collections import Counter
from .resplit_models import *
from .resplit_pmt import *
from .util import *
from .openai import *

logger = logging.getLogger(__name__)

# ── 正则信号表 ────────────────────────────────────
# 章级：第X章 / Chapter X / 独立 "Y." / 目录条目
RE_SIG_CH_CN = r'^\s*#*\s*第\s*([零一二三四五六七八九十百0-9]+)\s*章'
RE_SIG_CH_EN = r'^\s*#*\s*Chapter\s+(\d+|[A-ZIVX]+)\b'
RE_SIG_CH_NUM = r'^\s*(\d{1,3})\.\s*\S'
RE_SIG_CH_TOC = r'^\s*第\s*([零一二三四五六七八九十百0-9]+)\s*章[^\n]{0,40}\.{2,}\s*\d+'
# 部分级：第X部分 / Part X
RE_SIG_PART_CN = r'^\s*#*\s*第\s*([零一二三四五六七八九十百0-9]+)\s*[部分篇]'
RE_SIG_PART_EN = r'^\s*#*\s*Part\s+(\d+|[IVX]+)\b'
# 节级：X.Y / X.Y.Z（只作节信号，绝不作章号）
RE_SIG_SEC = r'^\s*(\d{1,3})\.(\d{1,3})(?:\.(\d{1,3}))?\s*\S'
# 图级：图 X-Y / Figure X-Y
RE_SIG_FIG = r'(?:图|Figure|Fig\.?)\s*(\d{1,3})\s*[-–—.]\s*(\d{1,3})'
# 语义：学习目标 / 本章目标 / 小结 / 总结 / 思考题 / 本章要点
RE_SIG_SEM_START = r'^\s*#*\s*(学习目标|本章目标|内容提要|内容简介|概述|导读)'
RE_SIG_SEM_END = r'^\s*#*\s*(小结|总结|本章小结|本章要点|思考题|习题|复习题|关键术语)'
# 排版：Markdown 标题 / 分隔线
RE_SIG_MD_H = r'^\s*(#{1,6})\s+\S'
RE_SIG_MD_HR = r'^\s*([-*_]\s*){3,}$'
# 噪声：页眉页脚、页码残留、脚注、列表项、引文、段落中间断行
RE_SIG_NOISE_PAGENO = r'^\s*[-—–]*\s*\d{1,4}\s*[-—–]*\s*$'
RE_SIG_NOISE_FOOT = r'^\s*#*\s*(第\s*\d+\s*页|Page\s+\d+|-{0,2}\s*\d+\s*-{0,2}\s*$)'
RE_SIG_NOISE_LIST = r'^\s*([-*+]|\d+[.)])\s+'
RE_SIG_NOISE_QUOTE = r'^\s*>'
RE_SIG_NOISE_FOOTNOTE = r'^\s*\[\^?\d*\]'

_CN_DIGITS = {
    '零': 0, '一': 1, '二': 2, '三': 3, '四': 4,
    '五': 5, '六': 6, '七': 7, '八': 8, '九': 9,
}
_CN_UNITS = {'十': 10, '百': 100}


def cn_num(text: str):
    """把中文数字（一~九十九/百）或阿拉伯数字转成 int；无法解析返回 None。"""
    if text is None:
        return None
    s = str(text).strip()
    if s.isdigit():
        return int(s)
    if not s or any(c not in _CN_DIGITS and c not in _CN_UNITS for c in s):
        return None
    total, section = 0, 0
    for c in s:
        if c in _CN_DIGITS:
            section = section * 10 + _CN_DIGITS[c] if section else _CN_DIGITS[c]
        else:
            unit = _CN_UNITS[c]
            section = (section or 1) * unit
            total += section
            section = 0
    return total + section or None


class ResplitAgent():

    def __init__(self, args):
        self.args = args
        self.asset_dir = path.join(
            getattr(self.args, 'dir', '.'), 'asset'
        )
        self.llm = OpenAIClient.from_args(self.args)

    # ── 行访问兼容 ────────────────────────────────

    @staticmethod
    def _line_no(line):
        """取行号。兼容 dict 与对象，避免与 lines_obj 字段冲突。"""
        if isinstance(line, dict):
            for k in ('no', 'line_no', 'index'):
                if k in line:
                    return line[k]
            return None
        for k in ('no', 'line_no', 'index'):
            v = getattr(line, k, None)
            if v is not None:
                return v
        return None

    @staticmethod
    def _line_text(line):
        """取行文本。兼容 dict 与对象，字段名依次尝试。"""
        if isinstance(line, dict):
            for k in ('text', 'content', 'md', 'raw', 'line'):
                if k in line:
                    return line[k] or ''
            return ''
        for k in ('text', 'content', 'md', 'raw', 'line'):
            v = getattr(line, k, None)
            if v is not None:
                return v
        return ''

    @staticmethod
    def _signals_hash(signals) -> str:
        return gen_objs_md5(signals or [])

    # ── Step1 正则信号 ────────────────────────────

    def extract_signals(self, lines) -> SignalResult:
        """[6.1] 提取正则候选信号。只输出信号，不决定最终边界。

        `matched_number` 保留原文匹配值，不做归一化。
        """
        signals: List[SplitSignal] = []
        for line in lines:
            no = self._line_no(line)
            if no is None:
                continue
            text = self._line_text(line)
            if not text or not text.strip():
                continue
            for sig in self._match_line(int(no), text):
                signals.append(sig)
        return SignalResult(signals=signals)

    def _match_line(self, no: int, text: str) -> List[SplitSignal]:
        """对单行匹配全部信号类型。一行可同时命中多种信号。"""
        out: List[SplitSignal] = []
        stripped = text.strip()

        def add(t, num=None, conf=1.0):
            out.append(SplitSignal(
                line_no=no, signal_type=t,
                matched_number=num, raw=stripped[:80],
                confidence=conf, source='regex',
            ))

        m = re.search(RE_SIG_CH_TOC, stripped)
        if m:
            add('chapter_cn', m.group(1), 0.9)
        else:
            m = re.search(RE_SIG_CH_CN, stripped)
            if m:
                add('chapter_cn', m.group(1), 1.0)
            else:
                m = re.search(RE_SIG_CH_EN, stripped)
                if m:
                    add('chapter_cn', m.group(1), 0.95)
                else:
                    m = re.match(RE_SIG_CH_NUM, stripped)
                    if m and not re.match(RE_SIG_SEC, stripped):
                        add('chapter_num', m.group(1), 0.6)

        m = re.search(RE_SIG_PART_CN, stripped) or \
            re.search(RE_SIG_PART_EN, stripped)
        if m:
            add('part', m.group(1), 0.9)

        m = re.match(RE_SIG_SEC, stripped)
        if m:
            add('section_xy', m.group(1), 0.8)

        m = re.search(RE_SIG_FIG, stripped)
        if m:
            add('figure_xy', m.group(1), 0.5)

        if re.search(RE_SIG_SEM_START, stripped):
            add('semantic_start', None, 0.7)
        if re.search(RE_SIG_SEM_END, stripped):
            add('semantic_end', None, 0.7)

        m = re.match(RE_SIG_MD_H, stripped)
        if m:
            add('md_heading', str(len(m.group(1))), 0.8)
        elif re.match(RE_SIG_MD_HR, stripped):
            add('md_heading', None, 0.3)

        if re.match(RE_SIG_NOISE_PAGENO, stripped) \
                or re.search(RE_SIG_NOISE_FOOT, stripped) \
                or re.match(RE_SIG_NOISE_FOOTNOTE, stripped):
            add('noise', None, 0.4)
        elif re.match(RE_SIG_NOISE_LIST, stripped) \
                or re.match(RE_SIG_NOISE_QUOTE, stripped):
            add('noise', None, 0.3)
        return out

    # ── Step2 三阶段 LLM 分章 ─────────────────────

    def split(self, lines, signals=None):
        cache_fname = path.join(
            self.asset_dir,
            'chspl_v2_' + gen_objs_md5(
                lines, self._signals_hash(signals),
            ) + '.yaml'
        )
        res = read_yaml_model(cache_fname, ChapterSplitResult)
        if res:
            return res
        ques = render_prompt(
            CH_SPLIT_PMT,
            text=json_dump_model(lines),
            signals=json_dump_model(signals or []),
        )
        parse_output = lambda s: parse_obj_as(
            ChapterSplitResult,
            json_repair.loads(ext_code_block(s))
        )
        res: ChapterSplitResult = self.llm.ask_chatgpt_retry(
            ques, self.args.oai_model, self.args, parse_output
        )
        write_yaml_model(cache_fname, res)
        return res

    def check_split(self, lines, starts, signals=None):
        cache_fname = path.join(
            self.asset_dir,
            'chk_spl_v2_' + gen_objs_md5(
                lines, starts, self._signals_hash(signals),
            ) + '.yaml'
        )
        res = read_yaml_model(cache_fname, CheckSplitResult)
        if res:
            return res
        ques = render_prompt(
            CH_CHK_PMT,
            text=json_dump_model(lines),
            starts=json_dump_model(starts),
            signals=json_dump_model(signals or []),
        )
        parse_output = lambda s: parse_obj_as(
            CheckSplitResult,
            json_repair.loads(ext_code_block(s))
        )
        res: CheckSplitResult = self.llm.ask_chatgpt_retry(
            ques, self.args.oai_model, self.args, parse_output
        )
        write_yaml_model(cache_fname, res)
        return res

    def judge_split(self, lines, starts, checks, signals=None):
        cache_fname = path.join(
            self.asset_dir,
            'jdg_spl_v2_' + gen_objs_md5(
                lines, starts, checks, self._signals_hash(signals),
            ) + '.yaml'
        )
        res = read_yaml_model(cache_fname, JudgeSplitResult)
        if res:
            return res
        ques = render_prompt(
            CH_JUDGE_PMT,
            text=json_dump_model(lines),
            starts=json_dump_model(starts),
            checks=json_dump_model(checks),
            signals=json_dump_model(signals or []),
        )
        parse_output = lambda s: parse_obj_as(
            JudgeSplitResult,
            json_repair.loads(ext_code_block(s))
        )
        res: JudgeSplitResult = self.llm.ask_chatgpt_retry(
            ques, self.args.oai_model, self.args, parse_output
        )
        write_yaml_model(cache_fname, res)
        return res

    def initial_split(self, lines, signals=None) -> List[InitialChapter]:
        """[6.2] 单窗口内的 split → check_split → judge_split。

        过滤非法行号（不在输入行号集合内的一律丢弃），按 `no` 升序构造
        InitialChapter。窗口切分与跨窗口去重由 orchestrator 负责。
        """
        starts = self.split(lines, signals=signals)
        checks = self.check_split(lines, starts, signals=signals)
        judges = self.judge_split(lines, starts, checks, signals=signals)

        valid_nos = {self._line_no(l) for l in lines}
        text_by_no = {self._line_no(l): self._line_text(l) for l in lines}
        accs = [
            a for a in (judges.chapter_starts or [])
            if a.no in valid_nos
        ]
        accs.sort(key=lambda a: a.no)

        chapters: List[InitialChapter] = []
        for i, a in enumerate(accs):
            chapters.append(InitialChapter(
                chapter_id=i,
                start_line=a.no,
                end_line=a.no,
                title_line=a.no,
                title_text=text_by_no.get(a.no, ''),
                boundary_confidence=a.confidence,
            ))
        return chapters

    # ── Step3 编号众数 ────────────────────────────

    def estimate_number_modes(
        self, lines, chapters, signals,
    ) -> List[ChapterNumberMode]:
        """[6.3] 分类型统计编号众数：chapter / section / figure 互不混合。

        分母是该类型候选总出现次数，频率 > 0.5 才采用。
        优先级：章级 > 节级 > 图级。无候选时 mode_number=None。
        """
        sigs = signals or []

        modes: List[ChapterNumberMode] = []
        for ch in chapters:
            window = [
                s for s in sigs
                if ch.start_line <= s.line_no <= ch.end_line
            ]
            title_no = cn_num(
                next(
                    (s.matched_number for s in window
                     if s.line_no == ch.title_line
                     and s.signal_type in ('chapter_cn', 'chapter_num', 'part')
                     and s.matched_number),
                    None,
                )
            )
            cands = {
                'chapter': self._numbers(window, ('chapter_cn', 'chapter_num', 'part')),
                'section': self._numbers(window, ('section_xy',)),
                'figure': self._numbers(window, ('figure_xy',)),
            }
            mode = ChapterNumberMode(
                chapter_id=ch.chapter_id,
                candidates=[
                    {'line_no': s.line_no, 'type': s.signal_type,
                     'number': s.matched_number}
                    for s in window
                    if s.signal_type in ('chapter_cn', 'chapter_num', 'part',
                                         'section_xy', 'figure_xy')
                ][:50],
            )
            for mtype in ('chapter', 'section', 'figure'):
                nums = [n for n in cands[mtype] if n is not None]
                if not nums:
                    continue
                counter = Counter(nums)
                top, times = counter.most_common(1)[0]
                freq = times / len(nums)
                if freq <= 0.5:
                    continue
                mode.mode_type = mtype
                mode.mode_number = top
                mode.mode_frequency = round(freq, 4)
                mode.candidate_count = len(nums)
                mode.mode_source = (
                    'initial_chapter' if title_no == top else 'signal_window'
                )
                break
            modes.append(mode)
        return modes

    @staticmethod
    def _numbers(signals, types) -> List:
        """按信号类型抽取整数编号，保留出现顺序（含重复）。"""
        out = []
        for s in signals:
            if s.signal_type not in types:
                continue
            n = cn_num(s.matched_number)
            if n is not None:
                out.append(n)
        return out

    # ── Step4 规则定号 ────────────────────────────

    def fill_chapter_numbers(
        self, chapters, modes, signals,
    ) -> SequencedResult:
        """[6.4] 按众数 + 递增保留 + 递减合并 + 无号回填确定章号。

        合并语义：扩上一章 end_line，不删原文。跳号不硬造中间章。
        """
        sigs = signals or []
        part_nos = {s.line_no for s in sigs if s.signal_type == 'part'}
        mode_by_id = {m.chapter_id: m for m in (modes or [])}

        out: List[InitialChapter] = []
        decisions: List[NumberingDecision] = []
        current = None

        for ch in sorted(chapters, key=lambda c: c.start_line):
            ch = ch.model_copy(deep=True)
            mode = mode_by_id.get(ch.chapter_id)
            cand = mode.mode_number if (
                mode and mode.mode_number is not None
                and mode.mode_frequency > 0.5
            ) else None
            # verdict = (action, final_number, reason, confidence, merged)
            if cand is not None and cand < 1:
                verdict = (
                    'reject_signal',
                    (current + 1) if current is not None else 1,
                    f'候选号 {cand} 非正整数，忽略', 1.0, False,
                )
            elif current is None:
                if cand is None:
                    verdict = ('infer_first', 1, '首章无编号候选，初始化为 1',
                               1.0, False)
                else:
                    verdict = ('accept', cand, f'首章采用编号众数 {cand}',
                               ch.boundary_confidence or 1.0, False)
            elif cand is None:
                verdict = ('infer_next', current + 1,
                           f'无编号候选，按上一章 {current} 递增', 1.0, False)
            elif cand == current:
                verdict = ('merge_prev', current,
                           f'编号 {cand} 与上一章重复，合并入上一章', 1.0, True)
            elif cand == current + 1:
                verdict = ('accept', cand, f'编号 {cand} 递增且连续，保留',
                           ch.boundary_confidence or 1.0, False)
            elif cand > current + 1:
                verdict = ('gap', cand, f'编号 {cand} 跳号，保留跳号不补中间章',
                           ch.boundary_confidence or 1.0, False)
            elif self._has_part_before(ch, part_nos):
                verdict = ('volume_reset', cand,
                           f'检测到部分/卷标记，编号 {cand} 按重置处理',
                           1.0, False)
            else:
                verdict = ('merge_prev', current,
                           f'编号 {cand} 递减且无重置标记，合并入上一章',
                           1.0, True)

            action, final_number, reason, confidence, merged = verdict
            decisions.append(NumberingDecision(
                chapter_id=ch.chapter_id,
                line_no=ch.start_line,
                previous_number=current,
                candidate_number=cand,
                final_number=final_number,
                action=action,
                reason=reason,
                confidence=confidence,
                source='rule',
            ))
            if merged:
                if out:
                    out[-1].end_line = ch.end_line
                continue
            ch.final_number = final_number
            ch.inferred = action in ('infer_first', 'infer_next',
                                     'reject_signal')
            out.append(ch)
            current = final_number

        return SequencedResult(chapters=out, decisions=decisions)

    @staticmethod
    def _has_part_before(ch, part_nos) -> bool:
        """章起始行前后 20 行内是否存在部分/卷标记。"""
        lo, hi = ch.start_line - 20, ch.start_line + 20
        return any(lo <= n <= hi for n in part_nos)

    # ── Step5 编号冲突复核 ────────────────────────

    def review_numbers(
        self, lines, chapters, decisions, signals,
    ) -> NumberReviewResult:
        """[6.5] LLM 只复核编号冲突，不重新分章。"""
        cache_fname = path.join(
            self.asset_dir,
            'num_rev_v1_' + gen_objs_md5(
                lines, chapters, decisions,
                self._signals_hash(signals),
            ) + '.yaml'
        )
        res = read_yaml_model(cache_fname, NumberReviewResult)
        if res:
            return res
        ques = render_prompt(
            CH_NUM_REVIEW_PMT,
            text=json_dump_model(lines),
            chapters=json_dump_model(chapters),
            decisions=json_dump_model(decisions),
            signals=json_dump_model(signals or []),
        )
        parse_output = lambda s: parse_obj_as(
            NumberReviewResult,
            json_repair.loads(ext_code_block(s))
        )
        res: NumberReviewResult = self.llm.ask_chatgpt_retry(
            ques, self.args.oai_model, self.args, parse_output
        )
        write_yaml_model(cache_fname, res)
        return res

    def apply_review_policy(
        self, chapters, reviews, signals,
    ) -> List[InitialChapter]:
        """[6.5] 应用复核策略。只接受 confidence >= 0.8 的建议。

        低置信保留规则结果并转入 need_human_review。
        """
        valid_nos = {c.start_line for c in chapters}
        out = [c.model_copy(deep=True) for c in chapters]
        accepted = 0
        for r in (reviews.reviews if isinstance(reviews, NumberReviewResult)
                  else (reviews or [])):
            if r.line_no not in valid_nos:
                logger.warn(f'[6.5] 复核行号 {r.line_no} 不在章节列表中，丢弃')
                continue
            if r.confidence < 0.8:
                logger.info(
                    f'[6.5] 章 {r.chapter_id} 复核置信度 '
                    f'{r.confidence} 过低，保留规则结果，转人工复核'
                )
                continue
            idx = next(
                i for i, c in enumerate(out) if c.start_line == r.line_no
            )
            ch = out[idx]
            if r.suggested_action == 'keep':
                continue
            if r.suggested_action == 'merge_prev':
                if idx == 0:
                    logger.warn('[6.5] 首章无法合并，保留原章')
                    continue
                out[idx - 1].end_line = ch.end_line
                valid_nos.discard(r.line_no)
                out.pop(idx)
                accepted += 1
                logger.info(f'[6.5] 章 {r.chapter_id} 合并入上一章')
                continue
            if r.suggested_action in ('change_number', 'volume_reset'):
                if r.suggested_number is None:
                    logger.warn(f'[6.5] 章 {r.chapter_id} 缺 suggested_number，忽略')
                    continue
                if not self._monotonic_ok(
                    out, idx, r.suggested_number, r.suggested_action,
                ):
                    logger.warn(
                        f'[6.5] 章 {r.chapter_id} 建议号 '
                        f'{r.suggested_number} 破坏单调性，忽略'
                    )
                    continue
                ch.final_number = r.suggested_number
                ch.inferred = False
                accepted += 1
                logger.info(
                    f'[6.5] 章 {r.chapter_id} 章号改为 '
                    f'{r.suggested_number}（{r.suggested_action}）'
                )
                continue
            if r.suggested_action == 'need_human_review':
                logger.info(f'[6.5] 章 {r.chapter_id} 需人工复核：{r.reason}')
                continue
            logger.info(f'[6.5] 章 {r.chapter_id} 动作 {r.suggested_action} 不改变章号')
        logger.info(f'[6.5] 复核采纳 {accepted} 条')
        return out

    @staticmethod
    def _monotonic_ok(chapters, idx, number, action='change_number') -> bool:
        """改号后除 volume_reset 外仍单调不减？

        change_number 要求严格大于上一章；volume_reset 允许递减。
        """
        prev = chapters[idx - 1].final_number if idx > 0 else None
        if action != 'volume_reset' and prev is not None and number <= prev:
            return False
        for c in chapters[idx + 1:]:
            if c.final_number is not None and number > c.final_number:
                return False
        return True

    # ── Step6 标题修复补丁 ────────────────────────

    RE_FRONT_BACK = re.compile(
        r'^(前言|序言|序|导言|引言|致谢|后记|编者的话|前言部分|'
        r'目录|Contents|关于作者|版权|摘要|参考文献|索引| Glossary|附录|'
        r'Foreword|Preface|Acknowledg|Contents|References|Index|Appendix)'
    )

    def repair_titles(self, lines, chapters) -> RepairResult:
        """[6.6] 生成标题修复补丁。只生成补丁，不直接改 lines。

        缺失序号且是标题 → insert_number（`第N章 ` 前缀，inferred=True）。
        标题层级过深 → downgrade_heading。
        front/back matter 默认不加章号。
        """
        by_no = {self._line_no(l): self._line_text(l) for l in lines}
        patches: List[RepairPatch] = []
        heading_levels = [
            self._heading_level(by_no.get(c.title_line, ''))
            for c in chapters
        ]
        levels = [lv for lv in heading_levels if lv]
        base_level = Counter(levels).most_common(1)[0][0] if levels else None

        for ch in sorted(chapters, key=lambda c: c.start_line):
            no = ch.title_line if ch.title_line is not None else ch.start_line
            old = by_no.get(no, '') or (ch.title_text or '')
            if not old.strip():
                continue
            number = ch.final_number
            level = self._heading_level(old)
            if number is None:
                continue
            if self.RE_FRONT_BACK.match(old.lstrip('# ').strip()):
                continue
            if level and base_level and level > base_level:
                body = old.lstrip('# ').strip()
                patches.append(RepairPatch(
                    line_no=no,
                    action='downgrade_heading',
                    old_text=old,
                    new_text='#' * base_level + ' ' + body,
                    inferred=True,
                    source='rule',
                ))
                continue
            if re.search(r'第\s*[零一二三四五六七八九十百0-9]+\s*[章部分篇]', old) \
                    or re.match(r'^\s*(Chapter|Part)\b', old, re.I) \
                    or re.match(r'^\s*\d{1,3}\.\d{1,3}', old):
                continue
            prefix = ('#' * level + ' ') if level else ''
            patches.append(RepairPatch(
                line_no=no,
                action='insert_number',
                old_text=old,
                new_text=f'{prefix}第{number}章 {old.lstrip("# ").strip()}',
                inferred=True,
                source='rule',
            ))
        return RepairResult(patches=patches)

    @staticmethod
    def _heading_level(text: str):
        """Markdown 标题层级；非标题返回 None。"""
        m = re.match(r'^\s*(#{1,6})\s+\S', text or '')
        return len(m.group(1)) if m else None