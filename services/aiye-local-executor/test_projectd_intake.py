from indago_job import apply_intake

def test_isolated_reading():
    spec = dict(ticket="ART-MODE-04", purpose="RC23 isolated D21",
                agent="cursor", agent_locked=True, mode="audit", max_turns=1,
                tools=[], drive_tools=False, prompt="Indago literature search")
    for kind in ("reasoning", "extraction"):
        item = dict(spec, kind=kind)
        assert apply_intake(item.copy()) == item
        assert apply_intake(dict(item, organ="indago"))["kind"] == "indago-hunt"
        assert apply_intake(dict(item, ticket="other"))["kind"] == "indago-hunt"
