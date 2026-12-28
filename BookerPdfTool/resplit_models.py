from pydantic import BaseModel
from typing import *

class CheckSplitLineResult(BaseModel):
    no: int
    overturn_probability: float
    alternative: str
    counter_evidence: List[str]
    keep_split: bool

class CheckSplitResult(BaseModel):
    reviews: List[CheckSplitLineResult]
    
class ChapterSplitLineResult(BaseModel):
    no: int
    confidence: float
    reason: str

class ChapterSplitResult(BaseModel):
    chapter_starts: List[ChapterSplitLineResult]

class JudgeSplitAccResult(BaseModel):
    no: int
    confidence: float
    final_reason: str
    accepted_evidence: List[str]
    rejected_evidence: List[str]
    need_human_review: bool

class JudgeSplitRejResult(BaseModel):
    no: int
    reason: str
    need_human_review: bool

class JudgeSplitResult(BaseModel):
    chapter_starts: List[JudgeSplitAccResult]
    rejected_lines: List[JudgeSplitRejResult]

# ── 六步流水线模型 ────────────────────────────────

class SplitSignal(BaseModel):
    """正则层提取的候选分章信号，仅供参考，不决定最终边界。"""

    line_no: int
    signal_type: Literal[
        "chapter_cn", "chapter_num", "part",
        "section_xy", "figure_xy",
        "semantic_start", "semantic_end",
        "md_heading", "noise"
    ]
    matched_number: Optional[str] = None
    raw: str = ""
    confidence: float = 1.0
    source: str = "regex"

class SignalResult(BaseModel):
    signals: List[SplitSignal] = []

class InitialChapter(BaseModel):
    """一个初步或最终章节。end_line 含端点。"""

    chapter_id: int
    start_line: int
    end_line: int
    title_line: Optional[int] = None
    title_text: Optional[str] = None
    boundary_confidence: float = 0.0
    final_number: Optional[int] = None
    inferred: bool = False

class ChapterNumberMode(BaseModel):
    """某章编号的众数估计。分类型统计，不跨类型混合。"""

    chapter_id: int
    mode_type: Optional[Literal["chapter", "section", "figure"]] = None
    mode_number: Optional[int] = None
    mode_frequency: float = 0.0
    candidate_count: int = 0
    mode_source: Literal["initial_chapter", "signal_window", "none"] = "none"
    candidates: List[dict] = []

class NumberingDecision(BaseModel):
    """规则层对单章编号的裁决，可追溯来源。"""

    chapter_id: int
    line_no: int
    previous_number: Optional[int] = None
    candidate_number: Optional[int] = None
    final_number: int
    action: Literal[
        "accept", "infer_first", "infer_next",
        "gap", "merge_prev", "volume_reset", "reject_signal"
    ]
    reason: str = ""
    confidence: float = 1.0
    source: Literal["rule", "llm", "inherited"] = "rule"

class SequencedResult(BaseModel):
    """Step4 输出：定号后的章节与逐章决策。"""

    chapters: List[InitialChapter] = []
    decisions: List[NumberingDecision] = []

class NumberReview(BaseModel):
    """LLM 对编号冲突的复核意见。"""

    chapter_id: int
    line_no: int
    current_number: int
    issue_type: str = ""
    suggested_action: Literal[
        "keep", "merge_prev", "mark_gap",
        "volume_reset", "change_number", "need_human_review"
    ] = "keep"
    suggested_number: Optional[int] = None
    confidence: float = 0.0
    reason: str = ""

class NumberReviewResult(BaseModel):
    reviews: List[NumberReview] = []

class RepairPatch(BaseModel):
    """Step6 生成的标题修复补丁，默认只 dry-run。"""

    line_no: int
    action: Literal["insert_number", "downgrade_heading", "noop"]
    old_text: str = ""
    new_text: str = ""
    inferred: bool = False
    source: str = ""

class RepairResult(BaseModel):
    patches: List[RepairPatch] = []

class FinalChapterSplitResult(BaseModel):
    """六步流水线的完整落盘结果，供诊断与人工复核。"""

    chapters: List[InitialChapter] = []
    signals: List[SplitSignal] = []
    modes: List[ChapterNumberMode] = []
    decisions: List[NumberingDecision] = []
    reviews: List[NumberReview] = []
    repairs: List[RepairPatch] = []
    diagnostics: dict = {}