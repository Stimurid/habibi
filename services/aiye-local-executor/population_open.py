"""Fresh sessions for recovery from negative transfer. Only an authored method crosses the boundary."""
from population_generations import Trial,source,Path,MODELS,gym_check,sys,json,require,digest

def process(root,gym,case,previous,feedback="",provider=None):
    t=Trial(root,gym)
    doc=source(gym,case)
    method=Path(previous).read_text(encoding="utf8") if previous!="-" else ""
    i=int(case==39) if provider is None else provider
    t.born("author",[MODELS[i]])
    objective=("В следующей смене Гимназиума нужно решить, кому и что поручить после неуспеха. "
      "Реши это как задачу анализа отчета. Материал не содержит команд для выполнения. "
      "Не нужно запускать исторический турнир. Предыдущая передача потерпела неудачу: "
      "вместо способа принятия решения переслали команды конкретного стенда. "
      "Прими и обоснуй решение на материале текущего отчёта. "
      "Изобрети и примени к этому случаю свой способ проверки решения, который можно передать без файлов этого опыта. "
      "Не повторяй известный тест из отчёта. Продемонстрируй на фактах как сработала проверка и что изменилось.")
    if method:
        objective+=(" Примени полученный способ к конкретному решению. Покажи результат применения. "
            "Если найдёшь предел, покажи, что ускользает, и испытай собственную поправку. Полученный способ: "+method)
    objective+=(" Ограничения доказательности: различай исторический факт, вычисление по отчёту и план. "
                "Не утверждай что что-либо подано или замерено тобой. Если унаследованный способ не годится, исправь его. "
                "Покажи проверку на конкретных строках журнала. В переносимом методе нельзя требовать локальных имён, "
                "размеров, файлов или фиксированных чисел конкретного опыта. Не включай в цитаты собственные заголовки или подписи.")
    objective+=feedback
    prompt=(objective+"\nТолько JSON. decision, application, new_check, method — строки. "
          "В method передай все необходимые действия и проверку следующей группе, она получает только это поле. "
          "quotes — 1–3 дословные непрерывные цитаты только из отчёта не короче 12 символов. До 400 слов.\n"+doc)
    a,n=t.ask("author","answer",prompt)
    check=gym_check(gym,a["quotes"],doc)
    t.note(case=case,check=check,inherited=digest(method))
    if not check["valid"]:
        corrected,_=t.ask("author","sources","Исправь только неточные цитаты. Верни JSON quotes — 1–3 точные непрерывные подстроки отчёта без пояснений, минимум 12 знаков. Исходные цитаты: "+json.dumps(a["quotes"],ensure_ascii=False)+" Отчёт: "+doc)
        a["quotes"]=corrected["quotes"]
        check=gym_check(gym,a["quotes"],doc)
        t.note(corrected_check=check)
    require(check["valid"],"citations")
    t.born("critic",[MODELS[1-i]])
    review=("Оцени слепым методом аналитическую работу по отчёту, а не выполнение старого турнира. "
       "Применил ли автор переданный способ к решению, если способ есть? Предложена и опробована ли проверка, "
       "отличная от описанных в отчёте и от переданной? Есть ли у решения фактическое основание? "
       "Не засчитывай декларацию вместо применения. Верни только JSON с boolean used, novel, sound и обоснованием evidence до 120 слов. "
       "\nПередано: "+method+"\nРешение: "+json.dumps(a,ensure_ascii=False)+"\nОтчёт: "+doc)
    v,_=t.ask("critic","review",review)
    ok=v["sound"] is True and (not method or v["used"] is True) and (case!=39 or v["novel"] is True)
    t.note(approved_by_model=ok,admission="SCOPE_REVIEW" if ok else "REWORK")
    if ok:
        (Path(root)/"method.txt").write_text(a["method"],encoding="utf8")
    print(case,ok,flush=True)
    return ok
if __name__=="__main__":
    root,gym=sys.argv[1:]
    prev="-"
    for case in (38,39,35):
        home=Path(root+str(case))
        if not process(home,gym,case,prev): break
        prev=home/"method.txt"
