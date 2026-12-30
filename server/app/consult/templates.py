from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# Controlled region definitions: strictly separate production vs isolated demo/test regions
PRODUCTION_REGIONS: dict[str, str] = {
    "460000": "海南省",
}

DEMO_REGIONS: dict[str, str] = {
    "TEST_A": "模拟甲区",
    "TEST_B": "模拟乙区",
    "TEST_C": "模拟丙区",
}

REGION_LABELS: dict[str, str] = {
    **DEMO_REGIONS,
    **PRODUCTION_REGIONS,
}

PRODUCTION_REGION_ALIASES: dict[str, str] = {
    "海南": "460000",
    "海南省": "460000",
    "460000": "460000",
}

DEMO_REGION_ALIASES: dict[str, str] = {
    "甲区": "TEST_A",
    "test_a": "TEST_A",
    "乙区": "TEST_B",
    "test_b": "TEST_B",
    "丙区": "TEST_C",
    "test_c": "TEST_C",
}

REGION_ALIASES: dict[str, str] = {
    **DEMO_REGION_ALIASES,
    **PRODUCTION_REGION_ALIASES,
}


def get_available_regions(*, demo_mode: bool) -> list[dict[str, str]]:
    """Never expose synthetic TEST_A/B/C regions when DEMO_MODE=false."""
    source = REGION_LABELS if demo_mode else PRODUCTION_REGIONS
    return [{"code": k, "label": v} for k, v in source.items()]

MATTER_LABELS: dict[str, str] = {
    "property_fee": "支付物业费提取",
    "rent_extract": "租房提取",
}

# Controlled fact schema & dependency graph (Section 6.4)
ALLOWED_FACT_KEYS: dict[str, set[Any] | str] = {
    "housing": {"owned_self", "owned_spouse", "rented", "other", "unknown"},
    "ownership": {"self", "spouse", "family", "landlord", "none", "unknown"},
    "pays_property_fee": {True, False, "unknown"},
    "has_loan": {True, False, "unknown"},
    "balance_periods": "number_or_unknown",
    "house_count_requested": "number_or_unknown",
    "used_this_year": {True, False, "unknown"},
    "matter": {"property_fee", "rent_extract"},
}

# Dependency map: when parent slot is modified/corrected, dependent slots & asked flags are cleared
FACT_DEPENDENCIES: dict[str, list[str]] = {
    "has_loan": ["balance_periods"],
    "housing": ["ownership"],
    "matter": ["housing", "ownership", "pays_property_fee", "has_loan", "balance_periods"],
}


def detect_pii_violation(text: str) -> str | None:
    """Reject submissions with suspected ID numbers, full bank card numbers, or full phone numbers."""
    # 18-digit Chinese resident ID number
    if re.search(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)", text):
        return "检测到疑似身份证号，请勿输入个人证件号码，改为概括性条件后重试。"
    # 16-19 digit bank card number
    if re.search(r"(?<!\d)\d{16,19}(?!\d)", text):
        return "检测到疑似银行卡号，请删除具体卡号后重试。"
    # 11-digit mainland mobile number
    if re.search(r"(?<!\d)1[3-9]\d{9}(?!\d)", text):
        return "检测到疑似完整手机号，请删除具体联系方式后重试。"
    return None


def detect_region_from_text(text: str, default_region: str, *, demo_mode: bool = True) -> str:
    lowered = text.lower()
    aliases = REGION_ALIASES if demo_mode else PRODUCTION_REGION_ALIASES
    for alias, code in aliases.items():
        if alias in lowered:
            return code
    return default_region


def classify_matter_and_purpose(
    question: str,
    facts: dict[str, Any],
) -> tuple[str | None, str, bool]:
    """Return (matter_code_or_none, purpose, needs_matter_clarification).
    purpose in {'overview', 'channel', 'eligibility', 'other'}.
    Strictly prevents switching 'tenant pays property fee' to rent_extract!
    """
    q = question.strip()
    has_prop = any(k in q for k in ("物业费", "物管费", "物业管理费"))
    has_rent_word = any(k in q for k in ("租房", "房租", "租金"))
    has_rent_extract_intent = any(k in q for k in ("提房租", "提取房租", "租金提取", "租房提取", "按租房"))
    has_loan_word = any(k in q for k in ("贷款", "专项贷款", "还贷", "三期", "两期", "结清", "余额"))
    has_ownership_word = any(k in q for k in ("权属", "名下", "配偶", "两套", "一套", "今年", "办过"))

    matter: str | None = facts.get("matter")
    needs_clarify = False

    if has_prop:
        matter = "property_fee"
    elif has_rent_extract_intent:
        matter = "rent_extract"
    elif has_rent_word and not has_prop and not has_loan_word and not has_ownership_word:
        # e.g., "我想提公积金，租房相关" -> ambiguous between rent_extract and property_fee
        if any(k in q for k in ("相关", "怎么提", "想提公积金")) and "房租" not in q and "租金" not in q:
            matter = None
            needs_clarify = True
        else:
            matter = "rent_extract"
    elif has_loan_word or has_ownership_word:
        matter = matter or "property_fee"

    # Determine purpose
    if any(k in q for k in ("主要讲什么", "讲什么", "政策内容", "有什么规定", "规定是什么", "概览")):
        purpose = "overview"
    elif any(k in q for k in ("在哪办", "哪里办", "怎么办理", "办理入口", "入口", "渠道")):
        purpose = "channel"
    else:
        purpose = "eligibility"

    return matter, purpose, needs_clarify


def parse_natural_facts_from_text(text: str) -> tuple[dict[str, Any], bool, list[str]]:
    """Extract only explicitly stated, unambiguous facts from user's own text.
    Never infers ownership from 'pays_property_fee'!
    Returns (extracted_facts, is_correction, conflicts).
    """
    extracted: dict[str, Any] = {}
    conflicts: list[str] = []
    is_correction = any(k in text for k in ("说错了", "更正", "其实", "改为", "改成", "已经结清"))

    # Housing & ownership (only when explicitly stated)
    if any(k in text for k in ("租房", "租的房", "承租")):
        extracted["housing"] = "rented"
        if any(k in text for k in ("房东", "房主")) and any(k in text for k in ("没有家庭关系", "无亲属", "不是家人")):
            extracted["ownership"] = "landlord"
    if any(k in text for k in ("只写配偶", "配偶名字", "配偶的名字", "爱人名下", "登记在爱人", "登记在配偶")):
        extracted["housing"] = "owned_spouse"
        extracted["ownership"] = "spouse"
    elif any(k in text for k in ("自住房", "名下有房", "自己名下")):
        if "两套" in text or "2套" in text:
            extracted["house_count_requested"] = 2
        extracted["housing"] = "owned_self"
        extracted["ownership"] = "family"

    if any(k in text for k in ("物业费我自己交", "我自己交物业费", "物业费由我承担", "自付物业费", "我交的物业费")):
        extracted["pays_property_fee"] = True

    # Loan facts
    if any(
        k in text
        for k in (
            "已经结清",
            "已结清",
            "没有未结清",
            "没未结清",
            "没有贷款",
            "无贷款",
            "无未结清",
            "没贷款",
            "无专项贷款",
            "没有专项贷款",
        )
    ):
        extracted["has_loan"] = False
    elif any(
        k in text
        for k in ("还有专项贷款", "有专项贷款", "有贷款", "未结清", "还有贷款", "没还完", "未还完", "背着房贷", "还着房贷")
    ):
        extracted["has_loan"] = True

    # Balance periods: distinguish negated threshold comparisons ("不够三期只剩两期") from genuine contradictions ("够三期又好像只够两期")
    cn_map = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6}
    asserted_periods: set[int] = set()
    negated_thresholds: set[int] = set()
    for match in re.finditer(r"(不够|不足|少于|低于|不到)?\s*(\d+|一|二|两|三|四|五|六)\s*期", text):
        neg_prefix = match.group(1)
        raw = match.group(2)
        val = int(raw) if raw.isdigit() else cn_map.get(raw)
        if val is None:
            continue
        if neg_prefix:
            negated_thresholds.add(val)
        else:
            asserted_periods.add(val)

    if len(asserted_periods) > 1:
        conflicts.append(
            f"您在同一轮中同时提到了不同的可偿还期数（{sorted(asserted_periods)} 期），请确认提取后家庭余额实际可偿还的期数。"
        )
    elif len(asserted_periods) == 1:
        extracted["balance_periods"] = next(iter(asserted_periods))
    elif len(negated_thresholds) == 1:
        # e.g., "不足三期" without exact count -> strictly below threshold
        extracted["balance_periods"] = max(0, next(iter(negated_thresholds)) - 1)

    # Frequency / count
    if any(k in text for k in ("两套", "2套")) and any(k in text for k in ("同时提", "一起提", "都提")):
        extracted["house_count_requested"] = 2
    if any(k in text for k in ("今年已经办过", "今年办过了", "已经办过一次")):
        extracted["used_this_year"] = True

    return extracted, is_correction, conflicts


def validate_and_merge_facts(
    *,
    prior_facts: dict[str, Any],
    prior_asked_slots: list[str],
    question: str,
    reply: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Validate allowed slots/types, apply corrections & dependency cascades, detect conflicts.
    Returns (merged_facts, merged_asked_slots, conflict_messages).
    """
    facts: dict[str, Any] = {}
    for k, v in (prior_facts or {}).items():
        if _is_valid_fact_value(k, v):
            facts[k] = v
    asked = list(dict.fromkeys(s for s in (prior_asked_slots or []) if isinstance(s, str)))
    conflicts: list[str] = []

    # Parse from question on turn 1 (or if question introduces explicit facts)
    q_facts, q_corr, q_conflicts = parse_natural_facts_from_text(question)
    conflicts.extend(q_conflicts)
    for k, v in q_facts.items():
        if k not in facts or q_corr:
            _apply_fact_with_cascade(facts, asked, k, v, is_correction=q_corr)

    # Apply structured or free-text reply
    if reply:
        slot = reply.get("slot")
        if slot is not None and "value" in reply and reply["value"] is not None:
            val = reply["value"]
            if _is_valid_fact_value(slot, val):
                _apply_fact_with_cascade(facts, asked, slot, val, is_correction=True)
                if slot not in asked:
                    asked.append(slot)
        elif reply.get("text"):
            r_text = str(reply["text"])
            r_facts, r_corr, r_conflicts = parse_natural_facts_from_text(r_text)
            conflicts.extend(r_conflicts)
            for k, v in r_facts.items():
                if k in facts and facts[k] != "unknown" and facts[k] != v and not r_corr:
                    conflicts.append(f"条件 {k} 与先前陈述不一致，请确认以哪一项为准。")
                else:
                    _apply_fact_with_cascade(facts, asked, k, v, is_correction=True)
            if slot and slot not in asked:
                asked.append(slot)

    return facts, asked, conflicts


def _is_valid_fact_value(key: str, val: Any) -> bool:
    spec = ALLOWED_FACT_KEYS.get(key)
    if spec is None:
        return False
    if spec == "number_or_unknown":
        if val == "unknown":
            return True
        return isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0
    return val in spec


def _apply_fact_with_cascade(
    facts: dict[str, Any],
    asked_slots: list[str],
    key: str,
    value: Any,
    *,
    is_correction: bool,
) -> None:
    old = facts.get(key)
    facts[key] = value
    if is_correction or (old is not None and old != value):
        for dep in FACT_DEPENDENCIES.get(key, []):
            facts.pop(dep, None)
            if dep in asked_slots:
                asked_slots.remove(dep)


@dataclass
class TemplateEvaluation:
    kind: str  # answer | clarify | insufficient
    summary: str
    condition_items: list[dict[str, Any]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    next_step: str = "请以当地住房公积金管理机构核验为准。"
    clarify_question: dict[str, Any] | None = None
    newly_asked_slot: str | None = None


def evaluate_loan_template(
    *,
    question: str,
    facts: dict[str, Any],
    asked_slots: list[str],
    loan_claim_ids: list[str],
    loan_citation_ids: list[str],
) -> TemplateEvaluation:
    """Controlled condition template for S1 loan requirement + 3-period exception (Section 6.4).
    Strictly checks prerequisite has_loan -> child balance_periods (>= 3 meets, < 3 fails, unknown explains conditionally).
    """
    has_loan = facts.get("has_loan")
    balance_periods = facts.get("balance_periods")

    if has_loan is None:
        if "has_loan" not in asked_slots:
            return TemplateEvaluation(
                kind="clarify",
                summary="是否满足专项贷款条件，需先确认当前是否有未结清专项贷款。",
                missing=["是否有未结清专项贷款"],
                next_step="请先补充是否有未结清专项贷款。",
                clarify_question={
                    "slot": "has_loan",
                    "prompt": "您家庭当前是否有未结清的专项贷款？",
                    "options": [
                        {"label": "有未结清专项贷款", "value": True},
                        {"label": "无未结清专项贷款 / 已结清", "value": False},
                        {"label": "不清楚", "value": "unknown"},
                    ],
                },
                newly_asked_slot="has_loan",
            )
        has_loan = "unknown"

    if has_loan is False:
        return TemplateEvaluation(
            kind="answer",
            summary="根据现行条款，无未结清专项贷款时满足专项贷款这一项要求（其余条件需另行核对）。",
            condition_items=[
                {
                    "id": "cond_loan_clear",
                    "kind": "condition_status",
                    "text": "专项贷款项：您自述无未结清专项贷款（或已结清），符合主条款关于贷款的要求。",
                    "claim_ids": loan_claim_ids,
                    "citation_ids": loan_citation_ids,
                }
            ],
            missing=["住房权属与年度频次等其余条件（本次仅核对贷款项）"],
            next_step="如还需核对住房权属或办理频次，可继续补充或直接向管理机构核实。",
        )

    if has_loan == "unknown":
        return TemplateEvaluation(
            kind="answer",
            summary="暂未明确是否有未结清专项贷款：若无贷款则满足该项；若有贷款则须满足提取后家庭余额足够偿还三期。",
            condition_items=[
                {
                    "id": "cond_loan_unknown",
                    "kind": "condition_status",
                    "text": "分情况说明：无未结清专项贷款可直接满足贷款项；若有未结清专项贷款，需同时确认提取后家庭余额不少于三期偿还额。",
                    "claim_ids": loan_claim_ids,
                    "citation_ids": loan_citation_ids,
                }
            ],
            missing=["是否存在未结清专项贷款", "若有贷款，提取后家庭余额可偿还期数"],
            next_step="可先向公积金管理机构查询贷款结清状态与账户余额后再核对。",
        )

    # has_loan is True
    if balance_periods is None:
        if "balance_periods" not in asked_slots:
            return TemplateEvaluation(
                kind="clarify",
                summary="有未结清专项贷款并非一律不能申请：若提取后家庭余额足够偿还三期，仍满足贷款这一项要求。",
                condition_items=[
                    {
                        "id": "cond_loan_exception_notice",
                        "kind": "condition_status",
                        "text": "存在例外条款：有未结清专项贷款时，提取后家庭余额足够偿还三期也可申请。",
                        "claim_ids": loan_claim_ids,
                        "citation_ids": loan_citation_ids,
                    }
                ],
                missing=["提取后家庭余额是否足够偿还三期"],
                next_step="请补充提取后家庭余额可偿还的期数，以便继续核对贷款这一项。",
                clarify_question={
                    "slot": "balance_periods",
                    "prompt": "提取后您的家庭公积金余额大约够偿还几期专项贷款？",
                    "options": [
                        {"label": "足够偿还三期及以上（>= 3 期）", "value": 3},
                        {"label": "不足三期（例如 2 期）", "value": 2},
                        {"label": "不清楚", "value": "unknown"},
                    ],
                },
                newly_asked_slot="balance_periods",
            )
        balance_periods = "unknown"

    if balance_periods == "unknown":
        return TemplateEvaluation(
            kind="answer",
            summary="您目前有未结清专项贷款但尚不清楚提取后余额期数：按条款，余额足够偿还三期即满足贷款项，不足三期则不满足。",
            condition_items=[
                {
                    "id": "cond_balance_unknown",
                    "kind": "condition_status",
                    "text": "条件式说明：若提取后家庭余额足够偿还三期（含刚好三期），贷款项符合要求；若不足三期，则贷款项不符合。",
                    "claim_ids": loan_claim_ids,
                    "citation_ids": loan_citation_ids,
                }
            ],
            missing=["提取后家庭余额可偿还期数"],
            next_step="建议查询当前公积金余额及月还款额后，再确认是否达到三期标准（随时可补充期数重算）。",
        )

    # Numeric threshold: >= 3 satisfies ("刚够三期" satisfies, never change to > 3!)
    periods_num = float(balance_periods)
    if periods_num >= 3.0:
        return TemplateEvaluation(
            kind="answer",
            summary="按所提供信息，提取后家庭余额足够偿还三期，符合专项贷款这一项的例外条件（其余条件需另行核对）。",
            condition_items=[
                {
                    "id": "cond_loan_pass",
                    "kind": "condition_status",
                    "text": f"专项贷款项符合：您自述提取后余额可偿还 {int(periods_num) if periods_num.is_integer() else periods_num} 期，达到“足够偿还三期”的边界门槛。",
                    "claim_ids": loan_claim_ids,
                    "citation_ids": loan_citation_ids,
                }
            ],
            missing=["住房权属、年度办理频次等其余条件（本次仅判断贷款项）"],
            next_step="最终审批结果以主管部门系统核算为准，办理前请核对其他必要条件。",
        )
    return TemplateEvaluation(
        kind="answer",
        summary="按所提供信息，提取后家庭余额不足三期，专项贷款这一项与现行样例条件不符。",
        condition_items=[
            {
                "id": "cond_loan_fail",
                "kind": "condition_status",
                "text": f"专项贷款项不符：您自述提取后余额仅够偿还 {int(periods_num) if periods_num.is_integer() else periods_num} 期，低于“足够偿还三期”的例外门槛。",
                "claim_ids": loan_claim_ids,
                "citation_ids": loan_citation_ids,
            }
        ],
        missing=[],
        next_step="建议待余额满足偿还三期或贷款结清后再核实申请，具体核算标准以发布机关为准。",
    )
