if __name__=="__main__":
    from population_generations import Trial,Path,json,sys,MODELS
    root=Path(sys.argv[1])
    candidate=Trial(root,sys.argv[2]).compete("control",MODELS[1],37,None,None,[],"")
    if candidate["step"]["pass"]:
        (root/"packet.json").write_text(json.dumps({"source":"control","method":candidate["method"]},ensure_ascii=False),encoding="utf8")
    print(candidate["step"])
