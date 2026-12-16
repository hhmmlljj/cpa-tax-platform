"""Plain-language explanations of each deadline, for business owners who
are not tax people. Chinese for now; add other languages as dicts."""

from __future__ import annotations

HELP_ZH = {
    "941": ("报第 {q} 季度 941", "告诉 IRS 这一季从员工工资里扣了多少联邦税和社保医保，以及你交了多少。"),
    "940": ("报 940 联邦失业税年报", "全年联邦失业税（FUTA），每名员工只算前 $7,000 工资，税率 0.6%。"),
    "W-2": ("发 W-2 给员工，报给 SSA", "每名员工一张，写全年工资和扣的税。员工拿它报个人所得税。"),
    "FED_DEPOSIT": ("交联邦工资税", "把代扣的联邦所得税和双方的社保医保交给 IRS，可用 IRS Direct Pay、EFTPS 或 IRS 企业账户。晚交会有罚款。"),
    "NEW_HIRE": ("报新员工", "入职 20 天内把新员工信息报给州政府，用于追讨子女抚养费。"),
    "1099-NEC": ("发 1099-NEC 给承包商，报给 IRS", "一年付同一个承包商满 $2,000（2026 年起）就要开。刷卡和支付平台付的钱不算。"),
    "945": ("报 945 备用预扣", "给没交 W-9 的承包商付款时扣下的 24%，在这张表上报给 IRS。"),
    "1040-ES": ("交你自己的预估税（第 {n} 期）", "老板的利润没人替你代扣税，所以每季度自己预交。按去年税额分四期交可以免罚款。"),
    "1040": ("个人报税（含 Schedule C）", "LLC 或个体户的利润和支出填在 Schedule C 上，跟个人所得税一起报。"),
    "1065": ("报合伙企业 1065", "合伙企业本身不交所得税，但要报表，并给每个合伙人发 K-1。"),
    "1120-S": ("报 S 公司 1120-S", "S 公司本身一般不交所得税，但要报表，并给每个股东发 K-1。"),
    "1120": ("报公司所得税 1120", "C 公司自己交 21% 的联邦所得税。"),
    "1120-W": ("交公司预估所得税（第 {n} 期）", "C 公司预计全年税额超过 $500 时要分四期预交。"),
}

STATE_HELP_ZH = {
    "SUI": ("报 {state} 州失业保险季报", "报这一季每个员工的工资，并交州失业保险。"),
    "SUI_EE": ("报 {state} 州失业保险季报", "阿拉斯加员工也要交失业保险，和公司部分一起报。"),
    "MBT": ("报内华达 Modified Business Tax", "季度工资超过 $50,000 的部分交 1.17%，雇主付的员工医保可以扣除。"),
    "PFML": ("报华盛顿带薪假和 WA Cares 季报", "员工带薪家庭医疗假保费和 WA Cares 长期护理保费在同一张季报上报。"),
    "LNI": ("报华盛顿 L&I 工伤保险季报", "按员工工时报工伤保险。"),
}


def explain(kind: str, period_label: str = "", jurisdiction: str = "US") -> tuple[str, str]:
    """(short title, one-sentence plain explanation)."""
    n = period_label.rsplit("-", 1)[-1] if "-" in period_label else ""
    q = n.removeprefix("Q")
    if kind in HELP_ZH:
        title, text = HELP_ZH[kind]
        return title.format(q=q, n=n), text
    suffix = kind.split("_", 1)[1] if "_" in kind else kind
    if suffix in STATE_HELP_ZH:
        title, text = STATE_HELP_ZH[suffix]
        return title.format(state=jurisdiction), text
    return kind, ""
