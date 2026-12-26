"""Admission of an experimental method is separate from the model's advisory verdict."""
from population_life import require

def admit(observations, claims, required, independent=False, owner=False):
    """Trusted observation IDs are assigned by the source curator, never the claimant.
    Keys are (case, branch, revision, input class, operation). Missing is not failure.
    """
    require(required and all(isinstance(x,tuple) and len(x)==5 and all(x) for x in required),"scope")
    issues=[]
    coverage=set()
    for case, refs, event in claims:
        if case not in required or not refs or not event:
            issues.append("outside scope or unsupported")
            continue
        evidence=[observations.get(r) for r in refs]
        if any(not item or item[0]!=case for item in evidence):
            issues.append("evidence from another operation")
            continue
        if event not in [item[1] for item in evidence]:
            issues.append("unobserved event")
            continue
        coverage.add(case)
    if coverage!=set(required): issues.append("incomplete coverage")
    if issues: return "REWORK",issues
    if independent is not True: return "INDEPENDENT_REVIEW",[]
    return ("ACCEPTED" if owner is True else "OWNER_REVIEW"),[]
