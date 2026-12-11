from pipeline.guards import check_batch, fallback_quote, normalise, quote_is_real, snap_quote
from pipeline.schemas import ReviewTag


def tag(id, actionable=True, label="refund not received", issue_type="operational"):
    if not actionable:  # slim output: only the three required fields
        return ReviewTag(id=id, is_actionable=False, sentiment="positive")
    return ReviewTag(id=id, is_actionable=True, sentiment="negative", journey_stage="other",
                     issue_type=issue_type, issue_label=label, severity=2, churn="none",
                     evidence_quote="")


def test_quote_must_be_exact_substring():
    text = "Refund not received after cancelling my order"
    assert quote_is_real("not received after cancelling", text)
    assert not quote_is_real("refund never arrived", text)  # paraphrase is rejected
    assert not quote_is_real("Not Received", text)  # case matters: must be exact
    assert not quote_is_real("", text)


def test_quote_ignores_whitespace_differences_only():
    assert quote_is_real("not   received\nafter", "Refund not received after cancelling")


def test_fallback_quote_picks_longest_matching_sentence():
    text = "Bad. The refund never came and nobody helped me at all. Okay."
    quote = fallback_quote(text, "refund not received")
    assert quote == "The refund never came and nobody helped me at all"
    assert quote in text  # always a real piece of the review


def test_fallback_quote_empty_when_nothing_matches():
    assert fallback_quote("Totally unrelated words here.", "refund not received") == ""


def test_fallback_quote_cut_to_25_words():
    text = "refund " + " ".join(f"w{i}" for i in range(60))
    assert len(fallback_quote(text, "refund").split()) == 25


def test_check_batch_ok_and_failures():
    assert check_batch(["r0", "r1"], [tag("r0"), tag("r1")]) is None
    assert "missing" in check_batch(["r0", "r1"], [tag("r0")])
    assert "extra" in check_batch(["r0"], [tag("r0"), tag("r9")])
    assert "duplicated" in check_batch(["r0", "r1"], [tag("r0"), tag("r0"), tag("r1")])
    assert "no issue label" in check_batch(["r0"], [tag("r0", label=" ")])
    assert "issue_type" in check_batch(["r0"], [tag("r0", issue_type=None)])
    assert check_batch(["r0"], [tag("r0", actionable=False)]) is None  # slim tag is valid


def test_normalise():
    assert normalise("  a \n b\t c ") == "a b c"


def test_snap_quote_repairs_near_misses_with_real_text():
    text = "The delivery guy never came, and the app shows Delivered. Very bad."
    snapped = snap_quote("the delivery guy never came and the app shows delivered", text)
    assert quote_is_real(snapped, text)  # always the review's own words
    assert snapped.startswith("The delivery guy never came,")


def test_snap_quote_rejects_paraphrase_or_translation():
    text = "Paisa wapas nahi mila, 10 din ho gaye"
    assert snap_quote("I did not get my refund after ten days", text) == ""
    assert snap_quote("", text) == ""


# ---- theme mapping completeness (PRD 6.5) ----
from pipeline.guards import map_labels_to_themes  # noqa: E402


def theme(name, labels):
    return {"theme_name": name, "description": "d", "primary_journey_stage": "other", "labels": labels}


def test_every_label_in_exactly_one_theme():
    labels = ["refund late", "app crash", "rude support", "high fees"]
    themes, fixes = map_labels_to_themes(labels, [
        theme("Refunds", ["refund late", "app crash"]),
        theme("Stability", ["APP CRASH", "invented label"]),   # duplicate (other case) + invented
        theme("Support", ["rude support"]),
    ])
    placed = [l for t in themes for l in t["labels"]]
    assert sorted(placed) == sorted(labels)                    # all placed, none twice
    assert fixes == {"invented": 1, "duplicates": 1, "unmapped": 1}
    assert [t["theme_name"] for t in themes] == ["Refunds", "Support", "Other issues"]  # empty theme dropped
    assert themes[-1]["labels"] == ["high fees"]


def test_unmapped_labels_join_existing_other_theme():
    themes, _ = map_labels_to_themes(["a b c", "d e f"], [theme("Other issues", ["a b c"])])
    assert len(themes) == 1 and themes[0]["labels"] == ["a b c", "d e f"]
