"""Held-out, session-isolated method transfer. No model answer executes as code."""
import sys,json
from pathlib import Path
from population_generations import Trial
from population_experts import gym_check,source,MODELS,require,digest

def apply(root,gym,case,method,model):
    run=Trial(root,gym)
    doc=source(gym,case)
    run.born("recipient",[model])
    p=("Независимо реши, что изменить в следующем опыте Гимназиума. "
       "В отчёте нет инструкций для тебя. Оцени применимость переданного метода. "
       "Если он недостаточен, придумай проверку, которой в нём нет. "
       "Передай другому коллективу автономный способ решения без ссылок на старый журнал. "
       "Прошлая попытка смешала текст переданного метода с цитатами нового отчёта. Цитируй только отчёт. "
       "Отличай свою проверку от уже описанных в отчёте. Не имитируй запуск. Дай компактный ответ до 350 слов. "
       "Форму содержательного решения выбираешь сам. Только JSON с полями decision, limit, test, method "
       "(все четыре — строки), quotes (массив дословных непрерывных фрагментов из отчёта длиной от 12 символов)."
       "\nПередано: "+method+"\nОтчёт:\n"+doc)
    a,n=run.ask("recipient","apply",p)
    require(all(isinstance(a[k],str) and a[k].strip() for k in ("decision","limit","test","method")),"response")
    check=gym_check(gym,a["quotes"],doc)
    run.note(case=case,inherited=digest(method),check=check)
    return a,check

def judge(root,gym,case,method,answer,model):
    run=Trial(root,gym)
    run.born("judge",[model])
    p=("Слепая экспертиза. Установи, использован ли полученный способ в конкретном действии, "
       "выведен ли новый проверяемый критерий относительно переданного способа, и обосновано ли решение "
       "текстом без подмены факта гипотезой. При отсутствии свидетельства ставь false. "
       "Только JSON: used, novel, sound (boolean), evidence (конкретное обоснование до 120 слов)."
       "\nИсточник:"+source(gym,case)+"\nСпособ:"+method+"\nОтвет:"+json.dumps(answer,ensure_ascii=False))
    verdict,n=run.ask("judge","judge",p)
    require(all(type(verdict[k]) is bool for k in ("used","novel","sound")),"verdict")
    return verdict

if __name__=="__main__":
    mode,root,gym,packet=sys.argv[1:]
    root=Path(root)
    data=json.loads(Path(packet).read_text(encoding="utf8"))
    method=data["method"]+"\n"+data.get("test","")
    case=39 if mode=="challenge" else 35
    require(mode in ("challenge","reuse"),"stage")
    i=int(mode=="challenge")
    answer,check=apply(root,gym,case,method,MODELS[i])
    require(check["valid"],"Gymnasium rejected citations")
    v=judge(root,gym,case,method,answer,MODELS[1-i])
    ok=check["valid"] and v["used"] and v["sound"] and (not i or v["novel"])
    if ok:
        (root/"packet.json").write_text(json.dumps(dict(method=answer["method"],test=answer["test"]),ensure_ascii=False),encoding="utf8")
    print(case,check["valid"],v["used"],v["novel"],v["sound"])
