---
name: warhub-osint
description: "Maintain WARHUB ADS-B, FIRMS, EONET, GDELT, USGS, Wikipedia and NOTAC/FAA NOTAM collectors. Use for source outages, observation freshness and raw-count versus anomaly-score mismatches."
---

# WARHUB 航空與公開情資

入口均位於 `scripts/fetch_data.py`。執行／封存見 [抓取與封存](../warhub-collection/SKILL.md)。來源 URL、REGIONS 與時間預算以當前常數為準，不把程式舊註解的「無速率限制」或「15 分鐘」當現行設定。

| 入口 | 來源／輸出 | 判讀與驗證重點 |
|---|---|---|
| `fetch_aviation` | `opendata.adsb.fi/api/v2/mil`，失敗才試 `api.adsb.lol/v2/mil`；`aviation` | 目前可見軍機，非軍方全量。先成功的來源即停止切換；分清分類數、地區範圍與異常基準 |
| `fetch_firms` | NASA MODIS 全球 24h CSV；`firms` | 確認欄位、UTC 觀測時間與 24h 範圍；熱異常含野火、工業等，不能直接標成戰火 |
| `fetch_eonet` | NASA EONET v3 開放自然事件；`eonet` | 開放事件及其 geometry 時間，非戰爭事件；保留事件類別、座標與時間 |
| `fetch_gdelt` | GDELT DOC API timelinevol；`gdelt` | 新聞報導強度，非新聞條數／衝突機率。逐地區記錄成功與 stale，其他 RSS 有新聞不能補此因子 |
| `fetch_gdelt_events` | GDELT 2.0 Events export 檔（lastupdate 清單＋最近8批）；`gdelt_events` | DOC 限流時的新聞強度備援：地區衝突事件（QuadClass 3/4）報導數佔全部事件報導數。與 timelinevol 定義不同，另存且只和自身48h基準比較 |
| `fetch_nuclear_seismic` | USGS FDSN event API；`nuclear_seismic` | 72h、試驗場周邊 150km 篩選；無地震須查詢成功才可成立，地震不等於核試 |
| `fetch_wikipedia_anxiety` | Wikimedia Pageviews；`wikipedia` | 英文條目、每日資料截至前一日；最近兩天均量比更早樣本中位數，至少 10 點才有值。是關注度代理，非群眾焦慮實測 |
| `fetch_notams` | NOTAC API（有 key）／FAA 舊路徑（無 key）；`notams` | 領空公告，查詢成功的空清單與 403／缺資料不同；不能用舊公告冒充新觀測 |

這些來源在每輪快收集中檢查，但實際觀測頻率不同。先核對各來源的資料时间和健康狀態，不只看根層 `updated_at`。GDELT／FAA 遇到封鎖、限流、非預期 HTML，保留缺值或 stale；遵循 `SourceBackoff`、來源總預算及單次 timeout，停止該輪來源，不能無限改 URL 或增加請求。

全球 WPI 的 FIRMS 因子自 2026-10-29 起只用「衝突區火點相對各自 7 天平常水準」（`scripts/firms_baseline.py`，見下方紀錄），原始全球總筆數仍不計分；地區卡的廣域軍機／火點不計入地區分數。198 架可見軍機與異常分數 0 可以同時成立，不能用原始筆數填上分數。資料不足的地區留空，不能為了滿版補安全等級。

驗證 `tests/test_source_budgets.py`、`tests/test_integrity.py` 與 `tests/test_frontend.cjs`。用 mock 檢查限流快速停止、來源整體 timeout、部分成功保留、新舊時間不混淆與原始數量仍可展示。若要換 API 或申請 key，先確認官方現行文件和帳戶可用權限，歷史 403／429 不代表永久不可用。

## GDELT 時間與跨輪冷卻

`scripts/gdelt_quality.py` 從DOC timeline的UTC date取observed_at，另記fetched_at、window_start、point_count。至少6點、排序去重檢查，拒絕缺日期、非有限／負數／超過100的百分比、過遠未來與超出49小時窗口；最新點超過6小時標stale，不計分。6小時是本專案容忍門檻，不是官方服務承諾。

401／403／429保存cooldown_until到各地區紀錄（既有data快照會封存）；Retry-After秒數限制1至24小時，缺少或不可解析時6小時。冷卻期間零來源請求、舊觀測时间不刷新，無歷史數值僅存stale與冷卻欄位。保留區域輪替、來源總時間預算與已完成地區資料。tests/test_gdelt_quality.py、tests/test_source_budgets.py驗證。

其他官方可評估資料為Events、EventMentions、GKG及DOC/GEO產品（https://gdeltproject.org/data.html）。自動新聞事件不等於已證實事件；不可把Events計數替代原timelinevol百分比。批次檔案供應與解析尚待實測，不宣稱已接入。

## Events／Mentions 單批驗證工具

`scripts/probe_gdelt_events.py --output <資料夾>` 最多查lastupdate清單與同批export／mentions ZIP共3次，每次20秒／5MB上限。只允許官方主機、相同批次、有效清單MD5與位元組數，ZIP單一正確檔名／展開50MB上限；不extract路徑。以官方V2 codebook核對61與16欄，保留原始兩份ZIP、manifest、SHA256與帶時間JSON報告。同批檔案存在就驗證重用，報告另存時間版。

事件ID連結mentions、保留無法連結的早期事件數，去重鍵eventID＋mentionTime＋URL＋sentence。不把多篇提及當多個事件；confidence是辨識信心而非事實為真機率。ActionGeo國碼為FIPS，不混用Actor國碼。root13/15/18/19/20僅供候選，不等於軍事事件；不計WPI、不顯示為實證戰況、不發通知。

手動Probe upstream sources選gdelt_events，資料與報告提供30天artifact；正常排程尚未接入，沒有完整時間覆蓋。20260912141500本機樣本：1036事件／3126提及／3064去重提及，其中1980指向更早批次；跨批次索引是下一階段，不能把單批當一天全量。tests/test_gdelt_events_probe.py驗證清單限制、完整性、欄數、提及去重與未連結事件。

## 跨批次本機索引

`scripts/gdelt_event_index.py --source <批次目錄> --database <SQLite檔>` 純離線匯入已保存且通過manifest／ZIP驗證的批次。以GlobalEventID連結mentions；事件每批版本保留，mentions按eventID＋mentionTime＋URL＋sentence去重，批次來源另存。相同批次相同雜湊不重複匯入，內容變動拒絕而非覆蓋；一批交易寫入，失敗不留下半批。

早期事件主檔缺少的mentions保留，後補批次可自動連結；只計已取得首末批次間15分鐘缺漏範圍，沒有gap不等於完整全天。article URL數不是獨立媒體數，也不是已核實事件數。資料庫／summary保存於指定目錄，可重新開啟及累積；原ZIP為重建依據。

手動gdelt_events probe artifact新增index與summary，但每個GitHub runner仍是獨立目錄，尚未跨run下載舊artifact或建立正式排程儲存；不能宣稱伺服器已持續累積。tests/test_gdelt_event_index.py驗證孤立提及後補、去重、修訂版本、缺批與失敗保護。

## 正式定期取樣與跨runner保存

`scripts/collect_gdelt_events.py` 在既有Update data成功收集後檢查data.json.gdelt_events_sampling.attempted_at，至少6小時間隔；fast模式略過，沒有新增cron。每次僅latest單批（最多3請求），不保證完整15分鐘事件流。失敗保留原index／last_success_at，stale=true並記attempted_at，避免頻繁重試；不發通知、不參與WPI。

原始ZIP以base64包入gzip，含manifest／取得時間，保存到archives/gdelt-events/<批次>_<SHA256>.json.gz。沿用來源封存暫存及Git推送重試，純資料／來源archive不部署。artifact是30天復原副本，GitHub archives才是長期資料。Vercel排除archives部署檔案。

每輪從GitHub checkout保留的最近32批原始archive驗證並重建SQLite索引（暫存記憶體），summary寫data.json.gdelt_events_sampling.index；舊原始archive不刪除，可離線全量重建。index視窗之外的事件可能無法連結，不代表原始資料消失。summary標示已處理批次與內部缺批；仍未加入前台事件列表。

tests/test_gdelt_sampling.py驗證6h限制、錯誤保留舊資料、archive還原與跨目錄重建；tests/test_deploy.mjs驗證來源新增不部署。主workflow對此額外步驟設2分鐘上限且錯誤不阻斷其他資料提交；強制逾時可能來不及寫attempted_at，不能宣稱所有失敗都已保存。

## FAA 跨輪退避與正式介面

fetch_notams遇401／403／429沿用cooldown_active／cooldown_deadline，預設6小時，Retry-After秒數限制1至24小時，保存到地區cooldown_until。冷卻期間零請求、原觀測時間不變且stale；無歷史值只記缺資料，不填零。成功恢復的地區用新觀測取代冷卻標記。測試test_notam_backoff.py覆蓋首次拒絕、跨輪重用及到期恢復。此機制只减少無效請求，不代表資料恢復。

FAA官方NMS頁與FAQ目前指引透過7-AWA-NAIMES@faa.gov申請NMS-API存取及文件：https://www.faa.gov/about/initiatives/notam 、https://www.faa.gov/about/initiatives/notam/faqs 。現有NOTAM Search網頁端點不是已授權的新API；未取得介面文件及存取前不能猜測URL或宣稱已遷移。申請或寄信需依使用者授權，skill不授予外部訊息權限。

Telegram摘要使用「目前可見軍機（ADS-B覆蓋不完整）」，逐項顯示分類數；缺欄位不補0，有效0保留，部分資料明示。航空／FIRMS的來源或source_health過期與錯誤優先顯示狀態，不把舊值當目前數量；FIRMS熱異常明示不等於戰火。tests/test_alert_content.py純離線覆蓋partial、stale、error、零值及缺資料，不增加來源請求或測試推播。

## NOTAC 正式 API 接入

2026-09-15 Denis 回信確認指定 FIR 覆蓋、可公開衍生摘要及可留存 API 副本。帳戶已註冊，使用者確認已存 GitHub Secret `NOTAC_API_KEY`。官方 authentication 文件的「尚無自助註冊」與目前帳號頁不一致，以已登入頁面為準；terms 頁尚未完整核對，不展示 NOTAC 自動產生的 readings／長文，公開介面僅展示自算統計與來源連結。

入口仍為 fetch_data.py:fetch_notams；有 NOTAC_API_KEY 時使用 notac_client.collect_regions，沒有 key 保持 FAA 舊路徑。來源失敗不切回 FAA 假裝新觀測。五區沿用 REGION_FIRS（UKBV、OIIX/LLLL、RCAA、ZKKP、RPHI）；每區 GET /api/v1/notam/，fir列表、status=active、sort=newest，最多2頁，每頁2credits。每輪最多10請求／20credits，逐來源至少110分鐘（含失敗），約兩小時排程每31天最多7440credits；更密的110分鐘理論上限約8120，額外手動驗證另計。帳戶10,000月額度、UTC月初重置，Beta後可能縮減，不能保證永久免費。每次讀X-Credits-Remaining，低於20暫停至下月，不買超額。

401/403停止後續區域並保存24h冷卻；402至下一UTC月初；429遵循Retry-After，不立即重試。分頁next必須同HTTPS主機、路徑與篩選，禁止redirect與key進URL；2MB上限、每頁20秒、每區42秒。缺count/next、頁面總數不符、重複ID、FIR不符、非active均不完整。完整合法空清單才total=0；其他total未知。最新部分結果放latest_attempt，保留旧observed_at/total/score並stale，舊值不計分。NOTAC查詢時間是取得 API active 狀態公告樣本的時間，active 不保證已進入生效期間，不冒充公告發布時間；公告原effective_start/end等留在來源metadata。

完整結果沿用既有關鍵字候選與人工score公式；僅同NOTAC來源、相同FIR、兩次完整且間隔不超過6h才算total_change，不比較FAA舊值。變化不是戰爭機率或軍事行動證據。index.html新增五區NOTAM觀察，顯示缺值、部分樣本、舊時間及比較累積；root過期時重繪，6h後停判讀。

source metadata以notac/<取得時間>_<SHA256>.json.gz不可覆寫保存，沿用WARHUB_SOURCE_ARCHIVE_DIR与既有Git/artifact封存。只存ID、編號、FIR、Q-code、狀態與來源時間欄位，不存token、readings或完整原文；不能聲稱全部HTTP回應已封存。測試test_notac_client.py全用合成fixture與mock，驗證限額、部分資料、零值、來源退避、原時間保留和archive。

手動Verify NOTAC access workflow執行scripts/check_notac.py：只讀RCAA最多2頁（最多4credits），無其他爬蟲、無通知、無正式data寫入，提供30天去除rows的摘要artifact。這是真實API呼叫，不能當離線測試；依本次串接驗證授權單次執行，失敗先看代碼不連續重跑。完整查詢或已核實的分頁預算停止可確認存取，但後者不表示資料齊全。

官方文件：https://notac.aero/api/search-notams/ 、https://notac.aero/api/authentication/ 、https://notac.aero/api/credits/ 、https://notac.aero/api/rate-limits/ 。文件示例count與列數可能不一致，真實資料仍須檢查，不照示例放寬完整性。

2026-09-15 03:08（台北）單次 Verify NOTAC access 已實測金鑰可用：RCAA 來源回報600筆，依2頁上限只取40筆，使用4credits、剩9996；reason=page_budget_reached，complete=false。這只是取得當時回應，不是現在額度或正式快照；不能宣稱600筆已收齊。未發通知、未寫正式data，不以這份驗證摘要冒充正常排程觀測。

樣本分析：collect_regions 新增 sample_danger/sample_closure，只計已驗證返回的 rows，不外推全FIR；sample_timing 依有時區的 effective_start/end 分 current/future/ended/unknown，缺起訖／矛盾時間保留unknown，API active不等於目前已生效。這些樣本欄位隨來源metadata封存；失敗仍保留旧 observed_at，另存 observed_provider 區分舊FAA數值。前端逐區顯示樣本及完整性，不把0個關鍵字候選當作0公告或已證實沒有軍事用途。測試 test_notac_client.py 覆蓋時段、部分樣本與來源保存。

cross-context.js 是純前端衍生閱讀排序，使用既有台海洞察與 NOTAC 最新嘗試；同題20–28小時比較且未到期才按 abs(delta_pp) 找出目前已展示題目中最大變動，不平均／加總不同YES題目，不推論風險方向。並列公告樣本覆蓋與原查詢時間，時間超過6小時停止。不是新來源抓取、因果檢驗或戰爭機率模型；不寫資料、不改WPI、不通知。test_cross_context.cjs 離線驗證缺值、有效0、期限、部分資料、原資料不變。

NOTAC 封存路徑 archives/notac/<ISO查詢時間（冒號換連字號）>_<SHA256>.json.gz 已納入 vercel-ignore-build.cjs 純資料跳過清單；與live data／其他archive同改時不部署。未部署的程式仍會觸發build，來源收集與保存頻率不變。test_deploy.mjs 以真實Git差異驗證。


## 2026-09-22 第一階段：NOTAC Delta 續接
上述2頁search僅保留給check_notac手動工具；正常fetch_notams透過collect_regions(incremental=True)改用notac_sync.collect_delta。官方https://notac.aero/api/notam-delta/：首次不送cursor，依next/next_cursor原樣續接，追上後取得修訂與撤銷。未加category/tag等會變更的主題篩選，FIR範圍沿用既有設定（中東為OIIX/LLLL同範圍）。目前未另做每日全量重建；來源若將公告移出FIR且不發withdrawal可能造成鏡像殘留，此限制仍需後續核驗。
每區每輪最多2頁，但保存sync_state後下一輪接續，不重抓首頁。共享最多8請求／輪、90／UTC日、2800／UTC月；delta每請求3credits，月上限8400credits（只涵蓋本程式已保存計數，手動工具／其他客戶端另計）。讀remaining少於23停止，保留20credit餘裕，401/403/402/429沿用共享冷卻。無新cron、不強制收集。
sync_state在notams各區內保留不透明cursor、FIR範圍、as_of、逐ID最小metadata與已解析關鍵字布林，無token/readings/原文。每頁全量驗證後才原子更新records及cursor；重複ID為upsert，slim撤銷按ID移除；失敗保留上一成功位置。只在next=null、as_of有效且未過6h時complete=true；部分狀態不計分，舊observed_at保留。已到截止／尚未開始的公告不加入目前總量；原欄位在state保留。不同protocol不接續比較。
sync_budget保存每區請求計數，先扣再I/O，成功提交快照後跨runner沿用；整個job或提交失敗可能遺失該輪計數，不能宣稱帳戶硬性總額度。來源回應remaining與月初冷卻仍保護免費方案。正常analysis/source archive保留狀態版本，無需另寫data檔。
tests/test_notac_sync.py離線驗證跨輪補齊、重複與修訂、撤銷、失敗不跳頁、原資料不变、來源時間、跨日月與本輪預算、有效0、舊觀測保存；原search工具測試保留。合併或部署不等於自然排程已完成初始同步，需另查正常快照的protocol／sync_state與complete。

## GDELT 事件檔備援（2026-10-08）

GDELT DOC API 對共用 IP（GitHub runner 及雲端主機）第一個請求即回 429，重試或換 URL 無效。`fetch_gdelt_events` 每輪讀 lastupdate 清單（1 請求）與最近8批 export（每批約60–130KB，最多8請求），共40秒預算、不重試；401／403／429 立即停止。最新批以清單 MD5／位元組驗證，較早批檢查 zip 單一檔名與61欄（清單只列最新批），最多缺2批，否則本輪失敗。下載以 iter_chunked 讀到結束並限制大小；不可用單次 `content.read(n)`，它只回傳已到達部分。

`scripts/gdelt_event_intensity.py`：GlobalEventID 去重；總數為所有事件 NumArticles，地區數為 QuadClass 3/4 且 Actor CAMEO 國碼或 ActionGeo FIPS 落在地區（南海另比對地名與中菲、中越成對）。每輪一個2小時樣本存入 `gdelt_events.series`（保留48h，同 window_end 取代不重複）。基準須≥12個先前樣本、跨≥24小時，且基準地區報導數合計≥30；否則 reason=baseline_accumulating／baseline_too_sparse，不計分、不補零。分數＝min(100, 50×本輪佔比／基準平均佔比)；有效零佔比為0分。超過6小時或本輪失敗標 stale，不計分。

計分：DOC 新鮮時優先；否則地區 `factors.gdelt` 用事件分數並標 `gdelt_source=events`，WPI `score.g_source=events`。history `score_basis` 分別記 `gdelt_events`／`g_events`，前端箭頭同樣對應，不與 DOC 分數比較。台海、朝鮮、南海每2小時常只有個位數報導，台海分數雜訊大、南海可能長期不足；部署後先累積約1–2天基準。tests/test_gdelt_event_intensity.py 以 mock 驗證計數、去重、基準門檻、有效零、限流停止、分段下載與計分基礎。

## NOTAM 相對基準（2026-10-08）

舊地區分數 min(100, danger×8 + 關閉40) 在繁忙 FIR 飽和：台北約19、中東約50、南海約26筆危險關鍵字公告，永遠100；烏克蘭／北韓長期約0。`scripts/notam_baseline.py` 改為各區自身7天基準：只收 complete、非 stale、有效時間與非負整數 danger 的觀測，依 observed_at 去重存於 data.json.notam_baseline。需≥12個較早樣本且跨≥24小時；分數＝min(100, 50×(本輪+1)／(基準平均+1))，平常＝50，+1 平滑讓 0 對 0 為50、3 對 0 為100。基準不足或本輪不完整時不計分、不用舊絕對分數，卡片仍顯示原始筆數與「累積中」。首次沒有序列時一次性從 archives 已保存分析快照（非 source_observation）回建最近7天真實觀測，最多讀800檔約數秒；不推測、不補值。地區 factors.notam_source=relative，history score_basis 記 notam_rel，前端箭頭同步對應，不與舊分數比較。關閉旗標照常顯示但不再加分。tests/test_notam_baseline.py 驗證基準門檻、平滑、去重、7天窗口、回建只讀分析快照與計分基礎。


2026-10-27「空中動態」卡（只改呈現，不改NOTAM／ADS-B收集或地區計分）：原「航空異常監控(AVI)」從收合的進階OSINT格移到台海區塊下方的#air-card，與領空公告合併。renderAirActivity逐地區讀regions[].factors：notam_danger（現在危險公告數）、notam_baseline（7天平常值）、notam_closure、avi_count，與notams[key].observed_at／stale。缺值顯示「無新鮮完整資料」或「平常值累積中」，0是有效值；airCompare：現在≥平常1.5倍且至少多3筆＝明顯偏多，≤一半且至少少3筆＝偏少，其餘＝跟平常差不多。摘要優先序：關閉公告→明顯偏多→都差不多→資料不足，並附全球可見軍機總數。avi-*元素id不變，renderAviation照舊填入；機型清單收進details。資料過期路徑呼叫renderAirActivity({})暫停判讀。測試：tests/test_frontend.cjs。


2026-10-27 GDELT events 批次缺檔修正：lastupdate.txt 常先於檔案上線，最新1–3批會暫時404；原本固定取最新8批、少於6批就整輪失敗（2026-10-27 15:31 即因此 ValueError，地區新聞強度全部變 stale）。fetch_gdelt_events 改為由新到舊逐批取，缺檔往前補，最多多試 BATCH_EXTRA=4 批（每輪至多 1 清單＋12 批，仍不重試），取滿8批即停；視窗起訖以實際取到的最舊／最新批次為準，latest_batch 為實際最新批。仍少於6批才失敗並沿用舊序列標 stale，不補零。tests/test_gdelt_event_intensity.py 覆蓋最新兩批404與大量缺檔。collect_gdelt_events.py（六小時原始封存抽樣）只抓清單所列最新批，未改。

2026-10-27 地區卡移除「參考（不計分）：熱異常 · 廣域軍機」行：軍機數已在空中動態卡逐區顯示，熱異常在地球圖與 FIRMS 卡；regions[].factors.firms_hotspots／avi_count 資料與計分不變。

2026-10-28 軍機異常基準修正（數據排查）：可見軍機數有強烈日內週期（美國白天約400–560架、夜間約120–200架），舊做法拿當下總數比「7天全部時段平均」，使每個美國下午都被算成+100%以上、WPI每天固定由約24跳到41。現改用 fetch_data.aviation_baseline：只取過去7天內、與現在UTC時刻相差±2小時的歷史讀數平均，需≥5筆且分布≥5天，否則不寫anomaly_pct（不計分，不當0）。summary.baseline_7d 現為「同時段7日平均」，另寫 baseline_samples。驗證：tests/test_aviation_baseline.py。GDELT事件檔台海單窗122篇（48小時平均約30篇）得滿分屬真實偏高，非計算錯誤；單一大新聞即可拉高，判讀時看region_articles。

2026-10-28 GDELT事件檔小量平滑（數據排查：南海平常每窗約10篇、常在0–30間跳動，20篇就被打成滿分100、地區升為HIGH）：regional_metrics 分數改為 50×(本窗篇數+20)÷(預期篇數+20)，預期篇數＝48小時平均占比×本窗總篇數，上限100。大地區（數百篇）幾乎不變（烏克蘭 54.8→54.7），小地區雜訊不再衝到0或100（南海20篇對約10篇：100→67.6），真正暴增仍滿分（台海122對30篇：100）。實測0篇為低分而非0（例：預期10篇時33.3），仍是有效值、不當缺值。SMOOTHING_ARTICLES 常數可調。驗證：tests/test_gdelt_event_intensity.py。

2026-10-28 地球圖改用 three.js 畫本體（只改前端）：WarGlobe 在地球接近畫面時載入 three-scenes.js 的 WarhubThree.globe（three@0.160.0，jsDelivr），以 WGLOBE_OCEAN／WGLOBE_PTS 畫立體海陸方塊與光照；投影與 2D 版相同（lam0、phi0、zoom、半徑 0.46×短邊），所以國名、戰區圈與 FIRMS 火點仍由原 2D 程式畫在上層、位置對齊。沒有 WebGL 或下載失敗自動回到 2D 畫法。資料與計分不變。

2026-10-29 無市場地區改計「高於平常的幅度」（修正 #212 的誤判）：GDELT 事件檔與 NOTAM 相對分數都以「平常＝50」設計，而 HIGH 門檻是 45，無市場地區只靠這兩項時，一切正常也會被算成 HIGH（實例：韓國新聞比平常少 32%、NOTAM 與平常同為 0，卻得 45.7 HIGH；南海僅略高於平常得 53.6 HIGH）。現在 no_market 分支以 `no_market_excess` 轉換：max(0, (相對分數−50)×2)，平常或更少＝0、平常兩倍（相對分數上限 100）＝100；GDELT 若來自 DOC 百分比（非事件檔）本來就是絕對量，不轉換。原始 gdelt／notam 值仍保留在 factors 供顯示，實際計分值另存 factors.no_market_scored。有市場的地區計分不變。驗證：tests/test_integrity.py RegionNoMarketTests。

2026-10-29 地區卡主要新聞與跳升通知：`fetch_data.attach_region_headlines` 從 news（已依地區抽樣）為每區挑一則非 stale、http(s) 連結的標題，含導彈／空襲／發射／演習等軍事行動關鍵字（HEADLINE_ACTION）者優先，其次最新；寫入 regions[].headline {title, url, ts, source}，只作說明、不計分。前台 regionHeadline 顯示標題與時間，gdelt_delta ≥100% 時加「新聞量約為平常的 N 倍」。`alerts.region_jumps`：本輪 HIGH／CRITICAL 且比上一輪已知等級高兩級以上（WATCH→HIGH、ELEVATED→CRITICAL）才通知；INSUFFICIENT_DATA 不覆蓋已知等級；同區冷卻 REGION_JUMP_COOLDOWN_HOURS（預設 6）；只送站長個人 Telegram，不發公開頻道與 Discord；送達才記 region_alerted，失敗則下輪重試；開關 ALERT_REGION_JUMP。狀態存 _notify.region_levels／region_alerted；首輪沒有上一輪等級不通知。驗證：tests/test_region_jump.py、tests/test_frontend.cjs。

2026-10-29 地區卡 7 天走勢：前台 regionSpark 從 history.json（WW_HISTORY）畫各區最近 7 天分數折線（固定 0–100 刻度，虛線為 HIGH 門檻 45），只取 0–100 有效數字；無市場地區（factors.no_market）略過 NO_MARKET_RESCALED_AT（2026-10-29 07:20 UTC，改為高於平常幅度計分）之前的點，避免新舊算法混畫。不足 2 點不畫。只讀既有歷史，不增加抓取。

2026-10-29 地區跳升防誤報（使用者選擇）：GDELT 事件檔只看 2 小時窗，一則大新聞就能讓無市場地區衝到 100（實例：韓國 14:23 62.5 → 16:23 0）。`alerts.region_jumps` 改為兩段：跳升兩級到 HIGH+ 時，若 `_airspace_confirms`（notam_closure 或 NOTAM 相對分數 ≥75）立即通知（confirmed_by=airspace）；否則記入 `_notify.region_pending {key: {from, since}}`，下一輪仍在 HIGH／CRITICAL 才通知（confirmed_by=two_runs，約晚 2 小時），回落則取消；INSUFFICIENT_DATA 不取消也不覆蓋。冷卻、只送站長、送達才記 region_alerted 不變；送達失敗改留在 region_pending 下輪重送。訊息會註明「禁航公告同步升高，立即通知」或「已連續兩輪維持 HIGH 以上」。驗證：tests/test_region_jump.py。

2026-10-29 WPI 衛星火點因子改用相對基準（使用者選擇）：原本 F 因子永遠缺值，WPI 覆蓋率卡在 76%。`scripts/firms_baseline.py` 保存 `data.json.firms_baseline`（7 天，每個 FIRMS 取得時間一筆 `{at, counts}`；`firms.observed_at` 相同的輪次合併，stale／error／缺欄位不算樣本；有效快照中未出現的標籤＝0）。`firms.relative[region]` 以 REGIONS[].firms 標籤加總，分數＝min(100, 50×(現在+1)/(平均+1))，50＝平常，需 ≥8 筆且跨 24 小時；南海沒有火點區標籤所以不算。WPI `factors.f`＝各地區相對分數平均（`scoring.calculate_wpi`），快照 stale／error 或基準不足時為 None。首次無序列時從 archives 播種（約 30–40 秒）。地區分數不變，火點仍只是參考。秋季燒田會讓韓國、俄烏偏高，前台描述寫明「含野火與農業用火，不等於戰火」，WPI 摘要改為「由 N / 7 項計算」。/api/data 不送 firms_baseline。驗證：tests/test_firms_markets.py。

2026-10-30 地區卡顯示近 3 次中位數（使用者要求「忠實反映，不低估也不高估」）：新聞強度只看 2 小時窗，台海兩輪間可從 18 跳到 36 再回 24。`fetch_data.region_display` 在 build_region_risks 之後，把 regions[].score／level 改為「本輪 + 6.5 小時內前兩輪（同 MODEL_VERSION、有效數字）」的中位數，不用平均：單輪尖峰或掉 0 不顯示，連續兩輪的變化完整呈現、不被稀釋。本輪原值保存在 score_raw／level_raw，display.method＝median3（samples 為舊→新三值）／airspace（notam_closure 或 NOTAM ≥75，直接顯示本輪）／latest（前兩輪不足或本輪無分數）。history.json 的 regions 仍存原值（中位數以原值計算、7 天走勢畫原值），另存 regions_shown 供 24 小時趨勢箭頭比較同一種數字；metrics_daily 存原值。站長跳升通知 `alerts.region_jumps` 改讀原值，不受中位數延遲。卡片標「近 3 次中位數（本次 N）」。驗證：tests/test_region_display.py。

2026-12-05 地區等級加 3 分緩衝（使用者同意優化 5）：分數在門檻（25／45／65）附近來回時，顏色和等級一直跳。`fetch_data.sticky_region_level(score, previous_level)` 以上一輪 data.json 的 regions[].level 為起點，分數要高於門檻 +3（`LEVEL_BUFFER`）才升級、低於門檻 −3 才降級；分數本身不變。只套用在 display.method＝median3／latest；airspace 與無分數照舊。結果和單純門檻不同時記 `display.level_held=true`；level_raw 仍是本輪原值。回測 11/4–12/5 等級變動次數：台海 76→38、韓半島 60→36、烏克蘭 20→4、中東 16→0、南海 16→2。驗證：tests/test_region_display.py LevelBufferTests。

2026-11-30 8-bit 改版（使用者要求，只改前端）：新樣式在 `theme-8bit.css`（頁尾最後載入，覆蓋舊的行內樣式；像素字只用在標題／數字／標籤，閱讀文字用黑體）。首屏改為 `#hero-board`：`renderHeroBoard(regions)`（由 renderRegions 呼叫）顯示分數最高的合格地區與五區排行，只讀資料、不改分數；暫定或無分數的地區不排名並註明。地區卡改為 `.rc`（分段血條、像素階梯 7 天走勢 regionSpark），手機版三項分數與走勢收在「看三項分數與 7 天走勢」按鈕後。區塊順序：排行 → 地區卡 → 台海 → 新聞 → 空中動態 → TG → 披薩 → WPI 實驗（仍預設收合）→ 避難指南 → 中國 → 市場與背景。資料、計分、通知都不變。驗證：tests/test_frontend.cjs。

2026-12-01 版面調整（使用者要求）：披薩指數回到全頁第一個（使用者：最重要、要在上面），卡片開頭加「什麼是披薩指數？」三點說明（由來／怎麼看／怎麼解讀，明寫只是旁證）。原 three.js 3D 五角大廈圖換成像素夜景 `renderPizzaSkyline(states)`（SVG，每家店一棟樓，樓高＝人流 0–100、無即時值用平常這時段，亮窗＝營業中，排列不代表距離；手機每排 3–4 棟）；`pizzaOpenStates` 與營業計數不變，three-scenes.js 只剩地球圖使用。避難指南共用 `guides/style.css` 改為同一套 8-bit 樣式；卡片內的小區塊（店家圖、空中動態、台海市場等）改像素框。標題列改為隨內容長高（不再固定 58px 壓到跑馬燈）。

2026-12-01 區塊導覽列（使用者選擇，只改前端）：標題列下方 `#sec-nav`（披薩／地區／台海／新聞／空中／市場／指南），跟著標題列固定在上方；點擊跳到該區並以 `--hdr-h` 的 scroll-margin 避開標題列，IntersectionObserver 標出目前區塊。原本 `.container, header { position:relative }` 與 `html,body{overflow-x:hidden}` 讓標題列從來沒有固定，theme-8bit.css 改為 sticky 並用 overflow-x:clip。新增區塊時記得在導覽列補連結；tests/test_frontend.cjs 檢查每個連結都有對應區塊。


2026-12-01 載入速度：`/api/data?f=history.json` 經 `api/data.js` 的 `slimHistory` 只回最近 8 天、只留 ts／model_version／combined／regions／regions_shown／score_basis（約 207KB → 41KB）；repository 內 history.json 仍保存完整 31 天，不刪歷史。前台長期指標 metrics_daily.json 改為捲到 #md-sentinel 前 800px 才請求，不擋地區重繪。若前台新增讀 history 的欄位或需要超過 8 天，須同步改 HISTORY_KEYS／天數與 tests/test_api.mjs。

2026-12-01 交戰／開戰機率標示（使用者規則：確定開戰就標、打完就拿掉不留紀錄，除非又打起來）：index.html 的 `HOT_WARS`（以地區 key 為索引，kind＝war／ceasefire、since、checked、note）在最需要注意、地區排行與地區卡名稱旁顯示「⚔ 熱戰中」（排行縮為「⚔ 熱戰」）或「停火中」。人工維護、不由爬蟲判斷，也不改分數、等級或排序。目前 ukraine、mideast 為 war（中東：美伊 7 月停火破裂、荷莫茲封鎖與美軍海上封鎖、葉門武裝與沙烏地 11 月起互射）。只在多個可靠來源確認實際交火持續時列 war；正式停火但仍對峙才用 ceasefire；戰事結束就整筆刪除，不保留「曾開戰」標示。每次調整都更新 checked。沒有列在 HOT_WARS 的地區，若資料端 `regions[].war_odds.prob` ≥ WAR_ODDS_TAG_MIN（25）顯示黃色「開戰機率 N%」（排行「開戰 N%」），提示框列出盤口中文題目與截止日，註明是市場交易價格、不是本站判斷。tests/test_frontend.cjs 驗證標示只出現在對應地區、門檻與說明文字。
2026-12-01 中東涵蓋沙烏地／葉門（使用者要求）：胡塞武裝與沙烏地 11 月起互射，屬伊朗戰爭的延伸戰線，併入 mideast，不另開地區。GDELT Events `REGION_RULES['mideast']` 加 actors YEM／SAU、geo YM／SA；DOC `gdelt_q` 加 houthi／yemen／saudi。規則變寬時以 `gdelt_event_intensity.RULE_VERSIONS` 遞增該區版本：樣本存 `rule_versions`（舊樣本視為 1），基準只取與最新樣本同版本的樣本，所以 mideast 新聞強度會重新累積約 1 天（期間 reason＝baseline_accumulating、不計分），不會因為範圍變大而假性跳升；其他地區照舊。FIRMS 未加沙烏地（東部油田長期燃燒火點會蓋過衝突訊號），NOTAM 未加吉達 FIR（會混入既有基準）。驗證：tests/test_gdelt_event_intensity.py（Yemen/Saudi 計數、版本隔離）。

2026-12-01 規則擴大後的銜接（使用者回報中東從排行消失）：只用版本隔離時，mideast 新聞強度要累積約 30 小時（完整流程約每 2–3 小時一次）才計分，期間地區覆蓋率只剩 0.5 而被判資料不足、排行消失，等於低估熱戰地區。改為 `PREVIOUS_RULES` 保存擴大前的規則：每個樣本同時存 `region_articles_previous`（舊規則計數），新規則基準未滿 12 樣本／24 小時前，用舊規則的本輪計數對舊規則歷史計分（欄位 definition＝previous_rule），新基準就緒後自動切換。舊版本樣本的計數即視為舊規則計數。驗證：tests/test_gdelt_event_intensity.py PreviousRuleFallbackTests。

2026-10-29 主要新聞挑選：`headline_usable` 略過 Opinion／Editorial／Analysis／社論／評論／投書等，以及少於 6 字的標題（如只有「俄烏戰爭」）；排序改為中文標題優先 → 軍事行動關鍵字 → 最新。驗證：tests/test_region_jump.py HeadlineChoiceTests。

2026-12-01 地圖交戰標示：`renderWarMap` 把 `HOT_WARS[r.key].kind` 帶進地球圖的地區點；熱戰畫紅色虛線外框（亮暗變化，reduced-motion 時固定）、標籤改紅字加「· 熱戰」，停火為橘色虛線外框加「· 停火」；地圖下方說明在有熱戰時加「紅色虛線外框＝熱戰中」。與卡片標籤共用同一份 HOT_WARS，每週戰況檢查改了就一起變。

2026-12-02 資訊卡白話化（使用者要求用 UI UX Pro＋UX 文案原則逐卡檢查）：地區卡改照分數排序（與排行一致）；狀態列「多來源觀測 · 3/3 來源 · 近 3 次中位數（本次 N）」改為「3 項資料齊全 · 這次 N」（中位數說明放滑鼠提示 REGION_MEDIAN_TIP）；三項改名「市場／新聞量／空域公告」，新聞量顯示「偏多／偏少 N%」（<10% 持平、≤-95% 幾乎沒有），空域公告「N 筆（平常 M）」取整；Kalshi 參考移到新聞下方讓卡片等高。台海市場「YES 報價」改「市場認為會發生的機率」，變化寫「沒變／上升 N 個百分點（過去 24 小時）」。空中動態平常值取整、只在偏多／偏少時標籤。WPI 實驗指數移到免責聲明前。注意 i18n：數字後緊接中文的片段會先被「24 小時」之類的既有詞吃掉，數字盡量放句尾；不要產生單字片段（多、少、比）。

2026-12-29 新增第 6 區「美古衝突」（key `cuba`，使用者同意）：
- 新增地區要改的地方：`fetch_data.py` 的 REGIONS／REGION_FIRS、`news_sampling.QUERIES`＋TOPICS、`gdelt_event_intensity.REGION_RULES`＋ADDED_REGIONS、index.html 的 WARMAP_REGION_GEO（地球標籤）與國旗。tests/test_region_watch.py `test_every_region_is_wired_everywhere` 會檢查 key 是否全部一致。
- GDELT：舊樣本沒有新地區的數字。列入 ADDED_REGIONS 後，缺少該 key 的樣本視為「該區未知」而不是 0，也不會讓其他區的基準失效。`scripts/backfill_gdelt_region.py <key> [--write]` 可用公開匯出檔（預設 Google Cloud Storage 官方 bucket）補算 48 小時序列；只有總數與其他各區都和已存數字完全相同才寫入，不改觀測時間。
- NOTAM：哈瓦那 FIR `MUFH`，共用 NOTAC 每日 90／每月 2,800 次上限；自己的 7 天基準累積前不計分。
- 火點不列古巴（12–4 月甘蔗田焚燒會蓋過訊號）；軍機背景區新增「加勒比海」（北緯 15–24、西經 60–90），只作背景、不計分。
- `HOT_WARS` 新增 kind `strike`（標籤「被空襲」）：確認遭到空襲，但未見持續交戰、也沒有正式停火時使用。持續交火改 war；正式停火改 ceasefire；事件過去就刪除。預測市場題目裡的「effective ceasefire」不等於雙方宣布停火，不能當依據。

2026-12-29 地區清單提醒（`scripts/region_watch.py`，結果存 data.json `region_watch`，只通知站長、不計分、不顯示、不自動增減地區）：
- 考慮新增：不屬於任何地區的國家，同時有至少 5 題戰爭相關預測題、累計交易至少 25 萬美元。
- 考慮移除：近 14 天（至少 40 筆）分數都低於 25，且近 7 天平均題數不到先前高點（至少 4 題）的一半；有 HOT_WARS 標籤的地區不建議移除。
- `alerts.region_watch_hits` 連續兩輪成立才送，同一項 14 天內不重複；預測市場抓取失敗時不當成 0 題。開關 `ALERT_REGION_WATCH`。驗證：tests/test_region_watch.py。
