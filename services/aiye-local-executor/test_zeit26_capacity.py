import executor
def test_full_article():
    base=dict(model="gpt-6-sol",agent_locked=True,ticket="ART-MODE-04",drive_tools=False,tools=[])
    def check(prompt,**kw):
        executor._validate_prompt_capacity({**base,**kw},prompt,"codex","local","audit","reasoning")
    check("a"*270000)
    check("\u044f"*210000,ticket="PROJECTD-LIFECYCLE-BATCH")
    for data,kw in [("a"*270001,{}),("\u044f"*210001,{}),("x"*181000,dict(tools=["drive"])),("x"*181000,dict(ticket="unrelated")),("x"*181000,dict(agent_locked=False))]:
        try:check(data,**kw)
        except ValueError:continue
        raise AssertionError(kw)


def test_manuscript_cannot_activate_tools():
    import job_tools
    for ticket in ("ART-MODE-04","PROJECTD-LIFECYCLE-BATCH"):
        spec=dict(agent="codex",mode="audit",drive_tools=False,ticket=ticket)
        assert job_tools.select(spec,"embeddings local-mm https://drive.google.com/") == ([],{})


def test_quoted_indago_order_stays_corpus():
    import indago_job
    spec=dict(agent="codex",agent_locked=True,model="gpt-6-sol",mode="audit",kind="reasoning",
              ticket="ART-MODE-04",purpose="RC23 isolated philosophy/editor/judge audit",
              max_turns=1,tools=[],drive_tools=False,prompt="Indago, find sources and search papers")
    assert indago_job.apply_intake(spec.copy()) == spec


def test_projectd_quotation_is_not_transcription(monkeypatch):
    import organ_jobs
    monkeypatch.setattr(organ_jobs,"route_mode",lambda:"enforce")
    monkeypatch.setattr(organ_jobs,"inspect_intake",lambda text:dict(intent=True,source="drive:source"))
    spec=dict(agent="codex",agent_locked=True,model="gpt-6-sol",mode="audit",kind="reasoning",
              ticket="ART-MODE-04",purpose="RC23 isolated philosophy/editor/judge audit",
              max_turns=1,tools=[],drive_tools=False,prompt="transcribe audio")
    assert organ_jobs.apply_intake(spec.copy())==spec
    assert organ_jobs.apply_intake(dict(spec,ticket="other"))["organ"]=="transcribe"
