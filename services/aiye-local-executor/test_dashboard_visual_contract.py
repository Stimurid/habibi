"""Regression contract for the canonical live Habibi dashboard on Xiaomi.
Do not replace the existing UI with a simplified/old HTML template.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
from pathlib import Path
import re,unittest

PAGE=Path(__file__).with_name("dashboard.html")
class LiveHubDashboardContract(unittest.TestCase):
    def setUp(self):
        self.html=PAGE.read_text(encoding="utf-8")
    def test_all_six_panels_survive(self):
        for name in ("matrix","runq","origin","limits","repairs","tokens"):
            self.assertEqual(self.html.count('id="'+name+'"'),1,name)
    def test_all_provider_controls_remain(self):
        for fn in ("ctlGroups","ctlRows","ctlHtml","openCtl","renderRepairs","openJob","paintNisaba","renderLoad"):
            self.assertRegex(self.html,r"\bfunction\s+"+fn+r"\s*\(")
        for text in ("/api/block","/api/pin","/api/repair","data-act=","cursor_auto","cursor:named"):
            self.assertIn(text,self.html)
    def test_both_archive_markers_and_live_editor(self):
        self.assertIn('id="nisaba-primary"',self.html)
        self.assertIn('id="nisaba-secondary"',self.html)
        self.assertIn('href="/nisaba?account=primary"',self.html)
        self.assertIn('href="/nisaba?account=secondary"',self.html)
        self.assertIn("Аккаунт A",self.html)
        self.assertIn("Аккаунт B",self.html)
    def test_chat_memory_freshness_chip(self):
        self.assertEqual(self.html.count('id="cmem"'),1)
        self.assertRegex(self.html,r"function\s+paintChatMemory\s*\(")
        self.assertIn("d.chat_memory",self.html)
        self.assertIn("устарело",self.html)

    def test_rich_token_metrics_remain(self):
        for token in ("line_tokens","LT.day","LT.week","tokrow","t5(","shares","forecast_fraction","observed_age_minutes"):
            self.assertIn(token,self.html)
    def test_stale_codex_limit_names_the_collector_failure(self):
        for token in ('p.collector&&p.collector.ok===false', 'ce.code==="AUTH_EXPIRED"',
                      '"вход истёк"', '"сборщик не ответил"'):
            self.assertIn(token,self.html)
    def test_visual_redesign_not_retrograde(self):
        self.assertIn("HABIBI_UI_VISUAL_HIERARCHY_20261103",self.html)
        self.assertNotIn("не токены моделей",self.html)
        self.assertIn("#card .cb",self.html)
        self.assertIn("#limits .who .blk",self.html)
        self.assertIn("lastFetch",self.html)
    def test_chrome_memory_switch_shares_the_somnambulia_row(self):
        for required in ('id="sleepchrome"','id="sleepsec"','id="chromesec"','id="chromelimitsw"',
                         "function renderChromeLimit(","/api/chrome-memory-limit","общий потолок"):
            self.assertIn(required,self.html)
        self.assertIn("grid-template-columns:minmax(0,1fr) minmax(0,1fr)",self.html)
    def test_nisaba_markers_age_without_live_api_or_old_failed_label(self):
        for required in ("function nisabaElapsed(", "function nisabaDisplay(",
                         "archive_state||item.state", "lastNisabaSnapshot",
                         'setInterval(()=>{if(lastNisabaSnapshot)paintNisaba'):
            self.assertIn(required,self.html)
        section=self.html.split("function nisabaDisplay(",1)[1].split("function paintNisaba(",1)[0]
        self.assertNotIn('FAILED:"сбой"',section)
        self.assertIn('BACKFILL_PENDING',section)
        self.assertIn('BLOCKED_RATE_LIMIT',section)

    def test_one_alarm_surface_collects_existing_sources_and_both_disks(self):
        for required in ("function collectAlarm(d)", "d.alarmist", "d.ewb_panels", "d.nisaba", "d.chat_memory",
                         "d.treasurer", 'driveMetric("C"', 'driveMetric("D"', "smart_by_drive", "disk_rates"):
            self.assertIn(required,self.html)
        self.assertIn('aria-controls="alarmpop"',self.html)
        # traffic light (owner 2026-12-18): ПЦ only from the closed red list, any other broken thing is yellow ВН, nothing broken is ЗБС
        self.assertIn('const RED_SYSTEM=',self.html)
        self.assertIn('const active=Object.values(groups).flat().filter',self.html)
        self.assertIn('ЗБС: всё в порядке',self.html)
        self.assertIn('ПЦ: срочно, ${A.bad.length}',self.html)
        self.assertIn('ВН: требует внимания ${A.active.length}, срочного нет',self.html)
        self.assertIn('lengthAdjust="spacingAndGlyphs">ВН</text>',self.html)
        self.assertIn('d.auth_registry',self.html)
        # owner 2026-12-12: the letters sit INSIDE the marker (svg <text>), never in a separate label beside it
        self.assertIn('lengthAdjust="spacingAndGlyphs">ЗБС</text></svg></button>',self.html)
        self.assertIn('lengthAdjust="spacingAndGlyphs">ПЦ</text>',self.html)
        self.assertNotIn('alarmLabel',self.html)

if __name__=="__main__":unittest.main()
