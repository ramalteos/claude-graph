import pytest

from claude_graph.review import REPLY_RULES, SIGN, Limits, findings_message, parse_scan, reset_of

BOTS = ("alteos-dave-ai",)


def gql(head="h1", threads=(), reviews=(), comments=()):
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "headRefOid": head,
                    "state": "OPEN",
                    "isDraft": False,
                    "reviewThreads": {"nodes": list(threads)},
                    "reviews": {"nodes": list(reviews)},
                    "comments": {"nodes": list(comments)},
                }
            }
        }
    }


def thread(tid, first="coderabbitai", replies=(), resolved=False, outdated=False):
    """`replies`: "<login>[+][=<text>]" each; a trailing + signs it as an agent's reply."""

    def node(spec, text, n):
        who, _, said = spec.partition("=")
        signed = who.endswith("+")
        who = who.rstrip("+")
        body = (said or text) + ("\n\n— me-dev " + SIGN if signed else "")
        kind = "Bot" if who == "coderabbitai" else "User"
        return {
            "author": {"login": who, "__typename": kind},
            "body": body,
            "url": f"u-{tid}" + (f"-r{n}" if n else ""),
            "createdAt": f"2026-01-01T00:{n:02d}:00Z",
        }

    chain = [node(first, "Guard the null", 0)] + [
        node(r, f"reply {n}", n) for n, r in enumerate(replies, 1)
    ]
    return {
        "id": tid,
        "isResolved": resolved,
        "isOutdated": outdated,
        "path": "src/a.ts",
        "line": 12,
        "first": {"nodes": chain[:1]},
        "recent": {"nodes": chain},
    }


def review(
    author, state, commit="h1", at="2099-01-01T00:00:00Z", body="", kind="User", url="r-url"
):
    return {
        "author": {"__typename": kind, "login": author},
        "state": state,
        "body": body,
        "url": url,
        "submittedAt": at,
        "commit": {"oid": commit},
    }


def comment(author, at, body):
    return {"author": {"login": author}, "createdAt": at, "body": body}


def test_an_unresolved_thread_whose_last_word_is_not_ours_is_a_finding():
    scan = parse_scan(gql(threads=[thread("T1")]), "me", BOTS)
    assert [(f.kind, f.where, f.who, f.text) for f in scan.findings] == [
        ("thread T1", "src/a.ts:12", "coderabbitai", "Guard the null")
    ]


@pytest.mark.parametrize(
    "t",
    [
        thread("T2", resolved=True),
        thread("T3", outdated=True),
        thread("T4", replies=("me+",)),
    ],
    ids=["resolved", "outdated", "answered by us"],
)
def test_resolved_outdated_or_answered_threads_are_not_findings(t):
    assert parse_scan(gql(threads=[t]), "me", BOTS).findings == ()


def test_a_bots_follow_up_after_a_signed_reply_does_not_reopen_the_thread():
    t = thread("T5", replies=("me+", "coderabbitai=Understood, I will leave it"))
    assert parse_scan(gql(threads=[t]), "me", BOTS).findings == ()


def test_an_unsigned_reply_from_our_account_is_the_owners_and_reopens_the_thread():
    t = thread("T6", replies=("me+", "coderabbitai", "me=validate the uuids like the create path"))
    (f,) = parse_scan(gql(threads=[t]), "me", BOTS).findings
    assert "account owner" in f.who
    assert "validate the uuids like the create path" in f.text
    assert f.url == "u-T6-r3"


def test_a_persons_reply_after_ours_reopens_the_thread():
    t = thread("T7", replies=("me+", "alice=still wrong after the fix"))
    (f,) = parse_scan(gql(threads=[t]), "me", BOTS).findings
    assert f.who == "alice" and "still wrong after the fix" in f.text


def test_an_unsigned_reply_alone_is_not_an_agents_answer():
    assert parse_scan(gql(threads=[thread("T8", replies=("me",))]), "me", BOTS).findings


def test_a_review_body_answered_by_a_later_comment_from_our_account_is_not_a_finding():
    body = "Reviewed at h1: 0 bugs; 1 misaligned; 0 smells."
    dave = review("alteos-dave-ai", "COMMENTED", at="2026-01-01T00:00:00Z", body=body)
    answer = comment("me", "2026-01-02T00:00:00Z", "Re r-url: kept on purpose. — me-dev " + SIGN)
    assert parse_scan(gql(reviews=[dave], comments=[answer]), "me", BOTS).findings == ()
    ask = comment("me", "2026-01-02T00:00:00Z", "@alteos-dave-ai review")
    assert parse_scan(gql(reviews=[dave], comments=[ask]), "me", BOTS).findings, (
        "asking the bot again is not an answer"
    )


def test_a_dave_review_body_with_bugs_or_misaligned_points_is_a_finding():
    body = "Reviewed at h1: 1 bug; 0 misaligned; 2 smells."
    scan = parse_scan(gql(reviews=[review("alteos-dave-ai", "COMMENTED", body=body)]), "me", BOTS)
    assert [f.kind for f in scan.findings] == ["review body"]
    smells = "Reviewed at h1: 0 bugs; 0 misaligned; 3 smells."
    assert (
        parse_scan(
            gql(reviews=[review("alteos-dave-ai", "COMMENTED", body=smells)]), "me", BOTS
        ).findings
        == ()
    )


def test_a_bots_changes_request_counts_on_the_head_only():
    rabbit = review("coderabbitai", "CHANGES_REQUESTED", kind="Bot")
    assert parse_scan(gql(reviews=[rabbit]), "me", BOTS).findings
    old = review("coderabbitai", "CHANGES_REQUESTED", commit="h0", kind="Bot")
    assert parse_scan(gql(reviews=[old]), "me", BOTS).findings == ()


IGOR = (
    "Approving. The move is verbatim.\n\nNon-blocking:\n"
    "- the version test checks the status but not the message\n"
    "- the PR body still cites CI on the old head"
)
R1, R2 = (
    "https://github.com/o/r/pull/1#pullrequestreview-1",
    "https://github.com/o/r/pull/1#pullrequestreview-2",
)


def igor(at="2026-01-01T00:00:00Z", commit="h0", state="APPROVED", body=IGOR, url=R1):
    return review("icostadev", state, commit=commit, at=at, body=body, url=url)


def findings(reviews=(), comments=()):
    return parse_scan(gql(reviews=reviews, comments=comments), "me", BOTS).findings


def test_a_persons_review_that_asks_for_something_is_a_finding_on_any_commit():
    (f,) = findings([igor()])
    assert f.kind == "review body" and f.who == "icostadev" and "checks the status" in f.text
    assert findings([review("alice", "CHANGES_REQUESTED", commit="h0")])
    assert findings([igor(body="LGTM, approving.")]) == ()


def test_a_qa_verdict_does_not_answer_a_review():
    verdict = comment("me", "2026-01-02T00:00:00Z", "**Verified** on h1. — me-qa " + SIGN)
    assert findings([igor()], [verdict])
    dave = review(
        "alteos-dave-ai",
        "COMMENTED",
        at="2026-01-01T00:00:00Z",
        body="Reviewed at h1: 0 bugs; 1 misaligned; 0 smells.",
    )
    assert findings([dave], [verdict])


def test_the_owners_own_comment_answers_any_review_before_it():
    assert findings([igor()], [comment("me", "2026-01-02T00:00:00Z", "Doing these later.")]) == ()


def test_an_agents_comment_answers_a_review_only_when_it_names_it():
    named = comment("me", "2026-01-02T00:00:00Z", f"Re {R1}: fixed in h1. — me-dev {SIGN}")
    assert findings([igor()], [named]) == ()
    other = comment("me", "2026-01-02T00:00:00Z", f"Re dave-ai's body: fixed. — me-dev {SIGN}")
    assert findings([igor()], [other])
    longer = comment("me", "2026-01-02T00:00:00Z", f"Re {R1}2: fixed. — me-dev {SIGN}")
    assert findings([igor()], [longer]), "review 12's link does not name review 1"


def test_a_reply_from_before_the_review_does_not_answer_it():
    early = comment("me", "2025-12-31T00:00:00Z", f"Re {R1}: earlier. — me-dev {SIGN}")
    assert findings([igor()], [early])


def test_a_command_to_a_bot_does_not_answer_a_person():
    for ask in (
        "@coderabbitai full review",
        "@alteos-dave-ai review please",
        "@alteos-dave-ai review",
    ):
        assert findings([igor()], [comment("me", "2026-01-02T00:00:00Z", ask)]), ask


def test_a_reply_answers_only_the_reviews_before_it():
    reply = comment("me", "2026-01-02T00:00:00Z", f"Re {R1}: fixed. — me-dev {SIGN}")
    later = review(
        "alice", "COMMENTED", at="2026-01-03T00:00:00Z", body="- SECOND-ROUND racy", url=R2
    )
    (f,) = findings([igor(), later], [reply])
    assert "SECOND-ROUND" in f.text


def test_empty_dismissed_and_bot_summary_reviews_are_not_findings():
    assert findings([igor(state="COMMENTED", body="")]) == ()
    assert findings([igor(state="DISMISSED")]) == ()
    summary = review(
        "coderabbitai",
        "COMMENTED",
        kind="Bot",
        body="Actionable comments posted: 1\n- src/a.ts: guard the null",
    )
    assert findings([summary]) == ()


def test_a_persons_later_verdict_settles_their_earlier_reviews():
    asked = review("alice", "CHANGES_REQUESTED", commit="h0", at="2026-01-01T00:00:00Z")
    settled = review("alice", "APPROVED", at="2026-01-02T00:00:00Z", body="LGTM now.", url=R2)
    assert findings([asked, settled]) == ()
    again = igor(
        state="CHANGES_REQUESTED",
        at="2026-01-02T00:00:00Z",
        commit="h1",
        body="RENAME-IT after all",
        url=R2,
    )
    (f,) = findings([igor(), again])
    assert "RENAME-IT" in f.text
    inline = igor(state="COMMENTED", at="2026-01-02T00:00:00Z", commit="h1", body="", url=R2)
    assert findings([igor(), inline]), "an inline-comment review is no verdict"


def test_the_coder_is_told_to_name_the_review_it_answers():
    assert "Re <the review's link>:" in findings_message((), 1)


def test_the_latest_review_of_the_head_decides_a_bots_approval():
    approved_last = gql(
        reviews=[
            review("alteos-dave-ai", "COMMENTED", at="2026-01-01T00:00:00Z"),
            review("alteos-dave-ai", "APPROVED", at="2026-01-02T00:00:00Z"),
        ]
    )
    assert parse_scan(approved_last, "me", BOTS).approved(BOTS)
    commented_last = gql(
        reviews=[
            review("alteos-dave-ai", "APPROVED", at="2026-01-01T00:00:00Z"),
            review("alteos-dave-ai", "COMMENTED", at="2026-01-02T00:00:00Z"),
        ]
    )
    assert not parse_scan(commented_last, "me", BOTS).approved(BOTS)
    older_head = gql(reviews=[review("alteos-dave-ai", "APPROVED", commit="h0")])
    assert not parse_scan(older_head, "me", BOTS).approved(BOTS)


def test_a_humans_approval_counts_and_a_bot_account_is_not_a_human():
    assert parse_scan(gql(reviews=[review("alice", "APPROVED")]), "me", BOTS).approved(BOTS)
    rabbit = review("coderabbitai", "APPROVED", kind="Bot")
    assert not parse_scan(gql(reviews=[rabbit]), "me", BOTS).approved(BOTS)


def test_a_review_from_before_the_ask_does_not_answer_it():
    scan = parse_scan(
        gql(reviews=[review("alteos-dave-ai", "COMMENTED", at="2000-01-01T00:00:00Z")]), "me", BOTS
    )
    assert not scan.answered("alteos-dave-ai", "2026-12-05T00:00:00Z")
    assert scan.answered("alteos-dave-ai", "1999-01-01T00:00:00Z")


LIMIT = "@me I could not finish the review because {why}"


@pytest.mark.parametrize(
    ("at", "why", "want"),
    [
        (
            "2099-01-01T14:39:12Z",
            "I hit the usage limit, which resets at 3:40 PM UTC.",
            "2099-01-01T15:40:00Z",
        ),
        ("2099-01-01T10:00:00Z", "the usage limit was reached.", "2099-01-01T15:00:00Z"),
        (
            "2099-01-01T01:48:24Z",
            "I reached my usage limit, which resets at 02:00 UTC.",
            "2099-01-01T02:00:00Z",
        ),
        (
            "2099-01-01T16:39:31Z",
            "I reached my usage limit, which resets at 5pm UTC.",
            "2099-01-01T17:00:00Z",
        ),
        (
            "2099-01-01T23:10:00Z",
            "I reached the usage limit until 1:05am UTC.",
            "2099-01-02T01:05:00Z",
        ),
    ],
)
def test_the_reset_a_usage_limit_reply_names(at, why, want):
    assert reset_of(LIMIT.format(why=why), at) == want
    scan = parse_scan(
        gql(comments=[comment("alteos-dave-ai", at, LIMIT.format(why=why))]), "me", BOTS
    )
    assert [(x.bot, x.reset) for x in scan.limits] == [("alteos-dave-ai", want)]
    assert scan.answered("alteos-dave-ai", at)


def test_a_busy_reply_or_someone_elses_comment_is_not_a_limit():
    busy = "@me I could not finish the review because I am still working on an earlier request"
    other = LIMIT.format(why="I reached my usage limit")
    scan = parse_scan(
        gql(
            comments=[
                comment("alteos-dave-ai", "2099-01-01T00:00:00Z", busy),
                comment("alice", "2099-01-01T00:00:00Z", other),
            ]
        ),
        "me",
        BOTS,
    )
    assert scan.limits == ()


def test_limits_are_remembered_per_bot_until_the_reset(tmp_path):
    limits = Limits(tmp_path)
    future = parse_scan(
        gql(
            comments=[
                comment(
                    "alteos-dave-ai",
                    "2099-01-01T14:39:12Z",
                    LIMIT.format(why="usage limit, resets at 3:40 PM UTC"),
                )
            ]
        ),
        "me",
        BOTS,
    )
    limits.record(future)
    assert limits.until("alteos-dave-ai") == "2099-01-01T15:40:00Z"
    past = parse_scan(
        gql(
            comments=[
                comment("alteos-dave-ai", "2000-01-01T14:39:12Z", LIMIT.format(why="usage limit"))
            ]
        ),
        "me",
        BOTS,
    )
    limits.record(past)
    assert limits.until("alteos-dave-ai") == "2099-01-01T15:40:00Z", (
        "an older reset never shortens it"
    )
    (tmp_path / "alteos-dave-ai").write_text("2000-01-01T00:00:00Z\n")
    assert limits.until("alteos-dave-ai") == "", "a passed reset is no limit"
    assert limits.until("nobody") == ""


def test_the_findings_message_names_each_thread_and_how_to_answer_it():
    scan = parse_scan(gql(threads=[thread("PRRT_1")]), "me", BOTS)
    msg = findings_message(scan.findings, 7)
    assert "thread PRRT_1" in msg and "u-PRRT_1" in msg
    assert "Fixed in <short sha>" in msg and "resolveReviewThread" in msg
    assert SIGN in msg and "without that signature" in msg
    assert "a human decides" not in msg, "a declined finding is settled by the agent"


def test_the_reply_rules_keep_replies_short_and_commit_trailers():
    from claude_graph.review import REPLY_RULES

    assert "one or two sentences" in REPLY_RULES
    assert "Co-Authored-By" in REPLY_RULES and "Never rewrite pushed commits" in REPLY_RULES


REFUSAL = (
    "Reviewed at h1: 0 bugs; 0 misaligned; 0 smells.\n\n"
    "Not approved: 1 review threads are still unresolved."
)


def test_answered_threads_left_open_are_listed_when_a_bot_refuses_over_them():
    scan = parse_scan(
        gql(
            threads=[thread("op1", replies=("me+=Left as is",)), thread("op2", resolved=True)],
            reviews=[review("alteos-dave-ai", "COMMENTED", body=REFUSAL, kind="Bot")],
        ),
        "me",
        BOTS,
    )
    assert [r.author for r in scan.refusals] == ["alteos-dave-ai"]
    assert [f.kind for f in scan.open_threads] == ["open thread op1"]
    assert "Left as is" in scan.open_threads[0].text and scan.open_threads[0].url == "u-op1-r1"
    assert scan.findings == () and scan.unresolved == 1


def test_a_review_that_does_not_refuse_over_threads_is_no_refusal():
    body = "Reviewed at h1: 0 bugs; 0 misaligned; 1 smell."
    scan = parse_scan(gql(reviews=[review("alteos-dave-ai", "COMMENTED", body=body)]), "me", BOTS)
    assert scan.refusals == ()


def test_the_coder_is_told_what_to_do_with_an_open_thread():
    assert "open thread" in REPLY_RULES and "leave it open" in REPLY_RULES
