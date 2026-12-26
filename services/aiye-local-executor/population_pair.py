"""Prospective use of the unapproved 39 proposal, unchanged, on both remaining reports."""
from population_open import process,Path,sys,json

if __name__=="__main__":
    base,gym=sys.argv[1:]
    receipt=Path(base+"fix39")/"waves.jsonl"
    method=json.loads(receipt.read_text(encoding="utf8").splitlines()[0])["answer"]["method"]
    f=Path(base+"fix39")/"experimental.txt"
    if f.read_text(encoding="utf8")!=method: raise ValueError("packet mismatch")
    for case,i in [(34,1),(33,0)]:
        try:
            process(base+"blind"+str(case),gym,case,f," Дай краткий ответ в пределах 200 слов. Применяй только доказуемые шаги.",i)
        except Exception as e:
            print(case,type(e).__name__,str(e)[:150])
