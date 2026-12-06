"""Run: python -m pytest placements/test_matcher.py  (or python placements/test_matcher.py)"""
import matcher

R, N = "23B9999", "Ravi Sharma"


def test_main_and_wait_sections():
    lines = ["Main List", "Name Roll Number", "Foo Bar 23B9998", "Wait List", "Ravi Sharma 23B9999"]
    r = matcher.scan(lines, R, N)
    assert r.hits[0].section == "waitlisted" and r.hits[0].how == "roll+name" and r.entries == 2


def test_neighbour_roll_is_not_a_match():
    assert not matcher.scan(["Nikhil 23B99990", "X 23B9998", "Y 123B9999"], R, N).found


def test_name_only_is_flagged_unconfirmed():
    h = matcher.scan(["Sharma Ravi | 24B0001"], R, N).hits[0]
    assert h.how == "name" and not h.confirmed


def test_typo_tolerant_name():
    assert matcher.scan(["Ravi Sharmar 23B9999"], R, N).found


if __name__ == "__main__":
    import sys; sys.path.insert(0, ".")
    for f in [v for k, v in dict(globals()).items() if k.startswith("test_")]:
        f(); print("ok", f.__name__)
