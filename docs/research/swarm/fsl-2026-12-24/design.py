"""Offline design suggestions, never launches jobs. No incremental model use.
The input expresses feasibility of each decomposition after scope/acceptance checks.
Rules are proposals for a shadow experiment, not learned causal effects."""
import json
from pathlib import Path

def propose(x):
    def out(code,why):
        return {'id':x['id'],'proposal':code,'why':why,'dispatch':False}
    if not x['authorized'] or not x['goal_locked']:
        return out('hold','Не определены права или версия приёмки')
    if x['verify_required'] and not x['verify_reserved']:
        return out('hold','Нет доступного независимого контроля')
    if x['blocked']:
        return out('hold','Не выполнена зависимость')
    if x['verified_tool_covers']:
        return out('tool','Проверенное средство покрывает вход')
    if x['missing_method']:
        return out('instrument_trial','Один автор и отдельное испытание нового средства в изоляции')
    if x['shared_mutable'] or not x['local_acceptance'] or not x['lossless_interface']:
        return out('single','Связное решение или существенная потеря при передаче')
    if x['independent_units']<2 or x['slots']<2 or not x['assembly_reserved']:
        return out('single','Нет независимого фронта, слотов либо ресурса на сборку')
    if x['needed_difference']:
        return out('mixed_trial','Проверить добавочную ценность различия — '+x['needed_difference'])
    return out('pool_trial','Одинаковый локальный тест, независимые входы')

if __name__=='__main__':
    cases=json.loads(Path(__file__).with_name('orders.json').read_text(encoding='utf-8'))
    print(json.dumps([propose(x) for x in cases],ensure_ascii=False,indent=2))
