---
name: warhub-activity
description: "Maintain WARHUB pizza-shop and bar foot-traffic collectors (own BestTime account). Use for missing shop data, setup/forecast state, closed-versus-unavailable states, usual-week baselines and paid-query cadence."
---

# WARHUB 披薩與酒吧人流

讀 `scripts/fetch_data.py` 的 `fetch_pizza`、`fetch_bars`、`besttime_live`，`scripts/pizza_traffic.py`（純函式，不發請求），`scripts/besttime_setup.py`（手動建檔）及 `scripts/data_quality.py`。執行與封存規則見 [抓取與封存](../warhub-collection/SKILL.md)。

| 入口 | 來源 | 輸出 |
|---|---|---|
| `fetch_pizza` | BestTime `/api/v1/forecasts/live`（與酒吧共用 `besttime_live`），只查 `data/besttime_venues.json` 已有 venue_id 的店 | `data.json.pizza`、`pizza_summary`、`pizza_index`（WPI z）、`pizza_events` |
| `fetch_bars` | BestTime `/api/v1/forecasts/live` | `data.json.bars`；需 `BESTTIME_API_KEY` |
| `venue_hours.py`（解析／判斷，不發請求）＋`fetch_data.stored_venue_hours` | 營業時間由 `fetch_popular_times` 約每月一次隨 Apify run 取得（placeDetails）；SerpApi 已停用（2026-12-01） | `data/venue_hours.json`；hours／permanently_closed 複製進 `data.json.venue_hours` |
| `besttime_setup.py`（非排程） | BestTime `POST /api/v1/forecasts`，每店成功 2／失敗 1 credit | `data/besttime_venues.json`：披薩店 venue_id＋usual_week、酒吧 venue_id、errors |

2026-10-28 起披薩人流只用自有 BestTime 帳號（使用者決定），已移除 PizzINT 來源、DEFCON、48小時回測卡與 pizza_backtest；research/ 與 archives/ 舊資料保留不改。網頁不顯示 PizzINT 名稱。下方較早日期的 PizzINT 筆記僅為歷史紀錄。

店家清單在 `pizza_traffic.PIZZA_VENUES`（顯示名 → BestTime 查詢名稱＋地址）。平常人流 usual_week 只在建檔時取得並存檔（BestTime 週一=0、每日 6AM–5AM；轉成週日=0、索引＝華府時鐘小時，18–23 格屬隔天），排程不重查週預測；重建檔才會更新。即時值僅美東 `America/New_York` 16:00–24:00、且已建檔的店查詢，每店每輪 1 credit；未建檔不查，以免付費拿 409／404。hourly_24h 由前一份 data.json 的同店紀錄累積，只留 24 小時內自己的讀數。

狀態要分開：`setup_needed`（未建檔）、`waiting`（非查詢時段）、`unavailable`（查詢失敗，保留 error_message）、`closed`（BestTime 明確 Closed）、有值時 `quiet`／`normal`／`busy`／`spike`。busy 需 ≥150% 且比平常 +20；spike 需 ≥200% 且 +30（≥250% 且 +40 為 EXTREME，供 alerts）；低於平常 60% 為 quiet。0 是有效空店。區塊等級：任一 spike 或 ≥2 家 busy＝爆單，1 家 busy＝偏忙，其餘正常。異常指數＝可比店家 max(0, 百分比−100) 平均（上限 100），少於 2 家可比時為 None，不當 0。

建檔須使用者同意花 credit：手動執行 `.github/workflows/besttime-setup.yml`，confirm 輸入 SPEND 才扣點，否則只列出店家與最多花費；預設只建尚未有 venue_id 的店，redo 才重建。排程更新從不建檔。

Google Maps Popular Times／BestTime 是店家人流訊號，無法直接證實外送訂單、軍方加班或軍事行動；酒吧冷清與披薩忙碌可能有共同原因，不能宣稱已驗證交叉預警能力。不記錄包含 private key 的完整請求 URL。

離線測試在 `tests/test_pizza_traffic.py` 與 `tests/test_integrity.py`。需覆蓋週預測轉換、未建檔／非時段／失敗／打烊分流、有效零、24 小時累積、只查已建檔店，以及建檔目標篩選。線上檢查可能耗用 BestTime credit，先用既有快照定位，只在需要時做有限請求。勿以測試本 skill 為由觸發 Telegram。

WPI v4.0 的人工權重公式與歷史維持原樣，calculate_wpi 標記 experimental=true；舊 WPI／披薩／酒吧放在預設收合實驗區。alerts.run_notifications 對 experimental=true 或缺旗標的舊快照停用 WPI 升級與披薩異常警報（環境開關也不覆蓋此限制），保留更新摘要及獨立熱異常觀測。摘要標示實驗，不顯示 DEFCON。不得宣稱人流證實加班、獨立驗證或已回測；不改抓取頻率、不刪歷史。tests/test_alert_delivery.py 以 mock 驗證停止警報且摘要／熱異常仍有效，前端測試驗證實驗區收合。

Telegram摘要由alerts._fmt_pizza_shops呈現：只有新鮮、is_open=true、有效0至100忙碌度與已知狀態的店家算即時樣本；明確未營業、缺值／過期分別計數。無即時樣本不能說沒有異常，部分样本的「未見偏忙／爆量」只限定有效樣本。已過期／失敗店家不出現在偏忙名單；缺percentage_of_usual不補0，標缺平時比較值。來源整體stale／unavailable優先顯示。tests/test_alert_content.py驗證有效零、缺值、打烊與過期；不改人流來源、通知政策或歷史。


2026-09-22 披薩48小時研究：scripts/pizza_backtest.py 純離線讀取 research/pizza-observations.json 與既有 archives/YYYY/MM 下分析快照；同輪 output 的 updated_at 為分析截止，來源 defcon_details.at_time 原樣保存。正常 fetch_data 產生 pizza_backtest 摘要，不新增API請求／排程／通知，不改WPI。分開DEFCON≤3與≤2，只計前次在門檻外、本次首次進入的觀測跨越；持續高警戒及重複來源時間不重算。缺值、來源過期超6小時、觀測間隔超6小時或衝突後高警戒列起點不明；觀測時間不是精確升級時刻。歷史每日值及軼聞不補造成觸發。
research/pizza-reviews.json 保存版本化重大行動定義與逐事件審核；候選空襲不是命中。只有附來源、審核時間、完整落在48小時內的行動時間範圍才算確認；負例須明確完成整個窗口核對，沒有新聞不等於無行動。尚有成熟窗口待核實則整組比例維持null，不從少數已確認正例推算命中率。兩組與窗口可重疊，Wilson區間未校正相依；未建立對照期基準前不得宣稱預測能力。reviewed_fraction僅診斷，不當作整組率；baseline_rate/predictive_lift保持null。讀檔錯誤不當零，封存讀取失敗停顯比例。
初次研究檔包含101份觀測（100封存加一份main快照）；原封存與歷史均不改寫。網站 pizza-backtest.js 使用靜態審核結果作初次顯示，之後採較新的快照摘要，不把舊研究時間說成即時。中英文切換不重新抓資料。tests/test_pizza_backtest.py、test_pizza_backtest.cjs及既有DOM suite驗證門檻、去重、缺值、48h邊界、審核、反序回覆與雙語；禁止執行fetch_data作測試。


2026-09-22證據呈現修正：pizza-reviews新增screenings，保存逐窗口的初步查找、雙語摘要、來源與checked_at；inconclusive／complete_window=false不改正式reviews，不轉為reviewed_no或命中。本輪只核對到候選動武、反恐空襲、計畫暫緩，部分官方頁403且精確時點／範圍不足，不能宣稱6窗已核實。前端獨立讀screenings與現有觀測摘要，不刷新歷史時間，主畫面直接列每次訊號與證據；四格改為確認符合／完整核對未見／仍不確定／觀測中，缺率顯示尚不能估計，方法另收合。沿用既有8bit主题Cubic11與PressStart2P，不改觀測演算法。

2026-09-23披薩48h呈現：統計常駐、事件與證據預設details收合，計算方法為獨立details。重繪分別保存兩者open，語言／門檻／資料更新不強制收合使用者已開啟的內容。只改UI，不改訊號自動累積或人工查核流程。
私有GitHub原始封存連結不再出現在公開披薩回測UI；保留原觀測時間與公開證據連結，後端archive欄位與歷史檔不刪除。

2026-10-27店家24小時長條圖：`pizza_hourly`（由`transform_pizza_shops`呼叫，同一次PizzINT請求，不增加請求或排程）另存兩欄。`hourly_24h`為上游`sparkline_24h`最近24筆`{at: 原recorded_at, v}`，v只收0–100，None＝無資料，0是有效空店，不互補。`usual_week`為`baseline_popular_times`轉成`'0'`(週日)…`'6'`(週六)各24格（索引＝美東小時），無效日鍵／小時／數值丟棄成None；週日＝0依店家平日／週末型態判斷，上游改格式時先比對辦公區店家（如We, The Pizza）平日高、週末低再調整。舊`sparkline`保留相容。前端`pizzaHourlyChart`以快照最新觀測時間的美東日期與星期：灰柱＝該星期平常值，亮柱＝同一美東日期的實測，虛線框＝資料時間所在小時；昨日點不畫，圖例只在格子上方顯示一次。這是Google平常人潮與實測對照，不代表訂單量。測試：tests/test_pizza_hourly.py、tests/test_frontend.cjs。

2026-10-27 PizzINT 上游停更：dashboard-data 每家店 data_source='none'、current_popularity 與 sparkline_24h 全為 null（24小時內0筆實測），屬上游無資料，非本站解析錯誤。前端 renderPizzaRadar 在全部店家 data_source==='none' 時顯示「來源 PizzINT 目前沒有提供即時人流（上游暫停，不是店家打烊）」，不當作打烊或零。Nighthawk Brewery & Pizza 已不在上游清單，從 SHOPS_TO_DISPLAY 與前端 PIZZA_SHOPS_DATA 移除；歷史快照不改。以 BestTime 為披薩店備援會耗用付費額度，需使用者另行同意。

2026-10-27 披薩店 BestTime 備援（使用者同意，僅美東下班時段）：fetch_pizza_besttime 只在 BAR_QUERY_ET_HOURS（美東16–24時，含夏令）且有 BESTTIME_API_KEY 時執行，只查 PizzINT current_popularity 為 null 且非 is_closed_now 的店（最多6家／輪，約每2小時一輪），不重試。場地用 PIZZA_BESTTIME_VENUES 的名稱＋地址（由 PizzINT Google Maps 座標反查）；BestTime 回傳場地座標須在 PizzINT 座標 0.4 公里內，無座標時門牌號與街名須相符，否則丟棄（避免同名分店）。只採 venue_live_busyness_available=true 的值；無值不補零、不代表打烊。transform_pizza_shops 只在 PizzINT 缺值時填入：busyness＝BestTime 即時值、percentage_of_usual＝即時÷預測×100（預測缺或為0則 None）、data_source='besttime'、recorded_at＝查詢時間，並把該點附加到 hourly_24h（source='besttime'）。PizzINT 有值時一律以 PizzINT 為準。pizza_index／DEFCON 仍只用 PizzINT，不以備援值計算。前端卡片標「來源：BestTime 備援」，source_health 註明備援店數。測試：tests/test_pizza_hourly.py（時段、只查缺值店、座標／地址比對、PizzINT 優先、有效零）、tests/test_frontend.cjs。

2026-10-27 備援診斷：首輪（美東16:35）結果 0/6，無位置不符警告，原因無從判斷。fetch_pizza_besttime 現在逐店記錄原因 used／no_live_value／venue_mismatch／http_<狀態>／invalid_schema／request_failed，寫入 log 與 data.json.pizza_backup={queried_at, reasons}（非下班時段或無 key 時為 null）。只供診斷，不影響店家值或指數；備援無值不補零。

2026-10-28 BestTime 錯誤說明：2026-10-27 23:08 一輪披薩6店與酒吧4家全部 HTTP 409（帳號層級問題，非地址或比對）。besttime_live 在非200時讀回應的 message（或 status／原文），去空白、遮蔽 API key、截 200 字，存為 error_message 並寫 log；酒吧在 data.json.bars[].error_message，披薩在 pizza_backup.messages{店名: 說明}。不重試、不改查詢時段或次數。

2026-10-28 披薩48小時卡簡化（使用者要求）：pizza-backtest.js 移除「展開事件與證據」「查看計算方法」兩個收合區與 research/pizza-reviews.json 前端讀取，四格數字改成一句：升到 DEFCON N 或更緊張共 X 次：確認有行動／核對後沒有／仍不確定／未滿48小時（起點不明>0 時另列不納入）；比例缺值顯示「準確率尚不能估計」，並保留「未核實不當成沒有行動」。後端 pizza_backtest.py 與審核檔不變。雷達摘要的上游暫停文字不寫來源名稱。WPI 覆蓋文字列出缺值因子（暫缺：披薩人流…；熱異常不計分）。

2026-10-28 BestTime 409 原因確定（使用者授權執行 besttime-setup，scope=all）：10 家店全部回 HTTP 409「Your free forecast credits are used up. Choose a plan to continue using Radar.」＝帳號免費額度已用完，不是程式或建檔流程問題；建檔與即時查詢都需付費方案。errors 已寫入 data/besttime_venues.json。換方案或補額度後，重跑 besttime-setup（confirm=SPEND）即可。

2026-10-28 披薩區塊 three.js 營業示意（使用者要求，只改前端、不加請求或扣點）：#pz-3d 顯示「披薩店營業中 x / 6」「酒吧營業中 y / 4」與 3D 示意圖（three-scenes.js 的 WarhubThree.pentagon，五角大廈居中，店家位置為近似座標）。前端 pizzaOpenStates：披薩 is_open=true＝營業、false＝未營業、其他＝未知；酒吧 live_available 有值或 open 為 true／'Open'＝營業，open 為 false／'Closed'＝未營業，其他（含非查詢時段 bars=[]）＝未知。柱高＝即時人流（0 是有效值），未知與未營業不補零。未知原因：pizza_summary.state 為 setup_needed→尚未建檔、off_hours 或 bars.off_hours→非查詢時段，否則本輪無即時資料。店名須與 PIZZA_VENUES／PENTAGON_BARS 一致，改名時同步 three-scenes.js VENUES。three.js 只在區塊接近畫面時從 jsDelivr 載入；無 WebGL 或載入失敗只顯示數字。驗證：tests/test_frontend.cjs。

2026-10-29 營業時間（使用者要求，SerpApi 免費方案）：Google 自 2026-02 起對資料中心 IP／匿名自動化顯示 limited view，Popular Times 從地圖頁、`tbm=map` JSON（info[84]）與 SerpApi google_maps（popular_times=null，購物中心亦同）消失；營業時間仍公開。`scripts/venue_hours.py` 手動執行（`.github/workflows/venue-hours.yml`，需 secret `SERPAPI_API_KEY`，可用 only 只重查部分店），查 6 披薩＋4 酒吧，比對門牌（同街名、門牌差 ≤30）避免分店錯誤，hours 存成 `'0'`(週日)…`'6'` 的 [開, 關] 分鐘，關 >1440 表示跨午夜；"Closed" 存 []（有效公休，不是缺值）；無法解析或缺任一天則不存並寫 errors；open_state 為 Permanently closed 時存 permanently_closed=true。前端 `openByHours` 以 America/New_York 時鐘判斷現在是否營業（含前一天跨午夜時段），每 5 分鐘重算；即時資料（is_open／live_available／Closed）優先於營業時間；永久停業的店不列入分母並註明。營業時間不是人流，不計分、不影響 WPI。2026-10-29 實測：Papa Johns 原地址 3400 Columbia Pike 已無此店，改 1014 S Glebe Rd；Extreme Pizza 改 1419 S Fern St（PIZZA_VENUES 同步，BestTime 建檔也用新地址）；Sine Irish Pub 已永久停業（是否從 PENTAGON_BARS 換店待使用者決定）。驗證：tests/test_venue_hours.py、tests/test_frontend.cjs。

2026-10-29 酒吧換店（使用者要求）：Siné（Sine Irish Pub, 1301 S Joyce St）Google 標示永久停業，PENTAGON_BARS 改為 Crystal City Sports Pub（529 23rd St S，距五角大廈約 2 公里，評論約 2,800 則，營業至 2 AM），由 SerpApi 以「bar」搜尋五角大廈周邊後挑選。venue_hours.json 已移除 Siné、補上新店營業時間；three-scenes.js VENUES 同步。新店尚未在 BestTime 建檔（besttime_venues.json 的 Siné 錯誤紀錄保留為歷史）；歷史快照中的 Sine Irish Pub 讀數不改。

2026-10-29 酒吧未建檔不查詢、店家卡依營業時間（使用者要求）：fetch_bars 只查 data/besttime_venues.json `bars` 已有 venue_id 的酒吧；一家都沒有時回傳 {available:false, setup_needed:true, bars:[]}，不發請求、不扣點，source_health bars 標 not_configured（不是 unavailable），前端寫「尚未在 BestTime 建檔，暫無酒吧人流」。披薩店卡沒有即時人流且 is_open 為 null 時，以 venue_hours 顯示「營業中 · 營業到 HH:MM」或「已打烊 · 今天／明天／週X HH:MM 開」，下一行「人流資料尚未取得」；有即時值或明確 Closed 時照舊。WPI 分數旁 #hero-wpi-basis 寫「由 N / 6 項計算 · 缺…」（熱異常依設計不計分，不算分母）。驗證：tests/test_integrity.py（未建檔不查、not_configured）、tests/test_frontend.cjs。

2026-10-29 披薩備援來源（使用者同意：自有資料抓不到時可用，前台不顯示來源名稱）：`fetch_data.fetch_pizza_backup` 每輪免費 GET 一次 `PIZZA_BACKUP_API`（pizzint.watch dashboard-data），`pizza_traffic.backup_shops` 解析同名店家的 baseline_popular_times（'0'週日…'6'，{hour, popularity}）與 current_popularity。build_shops 只在自有 BestTime 缺值時採用：usual_week 補平常人流；即時值須非 null 且 recorded_at 在 90 分鐘內（BACKUP_MAX_AGE），保留原觀測時間，data_source='backup'；自有即時值永遠優先。is_closed_now 不採用（營業狀態看 venue_hours）。未建檔但有備援平常人流且無即時值時 status／summary.state='baseline_only'（source_health partial、前台「目前只有平常人流，沒有即時人流」），有任何即時值 state='ok'，summary.backup_live 記備援即時店數。網頁、data.json sources 與 Telegram 皆不寫來源名稱。2026-10-29 實測：備援平常人流 6/6 店有、即時值 24 小時內全為 null。驗證：tests/test_pizza_traffic.py BackupTests。

2026-10-29 披薩改以公開來源為主（使用者決定「換成 PizzINT 的資料」，前台仍不顯示名稱）：上段「備援」改名為主要來源 feed——`fetch_pizza_feed`／`PIZZA_FEED_API`、`pizza_traffic.feed_shops`、`FEED_MAX_AGE`（90 分鐘），build_shops 以 feed 的平常人流與即時值優先，feed 沒有即時值時才用自有 BestTime 讀數（data_source='besttime'），feed 讀數標 data_source='feed'，summary.feed_live 記筆數。狀態判斷不變：未建檔＋有平常人流＝baseline_only；自有已建檔時仍分 waiting／unavailable。無即時值時前台至少顯示數據：卡片「平常這時段 N% · 即時人流尚未取得」、標題區「平常 N%／這時段 6 家平均 · 不是即時值」、摘要「華府現在平常的人潮約 N%」、3D 柱高改用平常這時段人潮；皆以華府時間現在小時從 usual_week 取值（usualNow，0 是有效值）。長條圖在沒有任何即時值時，虛線框標「現在」而非資料時間。異常指數仍只用即時值計算，平常值不計分。

2026-10-29 酒吧依營業時間：bars 沒有即時人流時（含 setup_needed），前台 renderPizzaBars 以 venue_hours 寫「現在營業中 x / N 家（依 Google 營業時間；暫無即時人流）」並列出每家「營業中 · 營業到…／已打烊 · …開／已永久停業」（#pizza-bars-hours）；有即時資料時原本的冷清判讀照舊。營業時間不是人流，不計分。驗證：tests/test_frontend.cjs。

2026-12-01 Apify 即時人流測試（使用者同意註冊 Apify 免費方案、存 `APIFY_TOKEN`）：手動流程 `.github/workflows/apify-probe.yml` → `scripts/apify_probe.py <actor>`，用 data/venue_hours.json 的 10 個 place_id 呼叫一款 Google Maps 爬蟲（scraperlink／coregent／compass），只印出每家店有沒有平常人流、有沒有即時值，不寫資料、不推播、不印 token。免費方案單價（2026-12 查 Apify actor pricing）：scraperlink 每家 $0.00075、coregent 每家 $0.0025＋每次啟動 $0.0025、compass 每家 $0.006。確認哪款拿得到即時值之前，不接進 fetch_pizza。

2026-12-01 `fetch_popular_times`（新入口，使用者同意 Apify 免費方案）：每輪一次 Apify `scraperlink~google-maps-scraper` run-sync，用 data/venue_hours.json 的 place_id 一次查 10 家（6 披薩＋4 酒吧），結果存 `data.json.popular_times {entries, usage{month, runs}, fetched_at}`（/api/data 不送）。`pizza_traffic.apify_entries`：popularTimes（星期名 × 6–23 時）→ usual_week（'0'週日…'6'，24 格，Google 沒列的小時保持 None）；popularTimesLivePercent → live（0 是有效值）；依儲存的營業時間（`venue_hours.open_at`）判定已打烊者不採即時值並標 closed（Google 打烊後仍可能回 0）；popularTimesStatus unavailable（實測 Highline RxR）→ usual 與 live 都是 None，不是 0。披薩：Apify 為主，缺的店才用公開 feed（全部有資料就不送 feed 請求），BestTime 只在已建檔時補；`data_source` 為 apify／feed／besttime，前台不寫來源名稱。酒吧：有 Apify 資料就走 `bars_from_popular`（delta＝即時−平常這小時，百分點），共用 `_bar_reading` 算冷清度；否則回到原 BestTime 路徑。預算：同一筆結果 75 分鐘內重用、每月最多 `APIFY_MONTHLY_RUNS=450` 次（約 $3.4／月；實價每 10 家約 $0.0075），先計次再呼叫（逾時仍可能計費）；失敗或跳過沿用上一份，即時值 90 分鐘後過期。HTTP 錯誤內容遮蔽 token。驗證：tests/test_popular_times.py；`.github/workflows/apify-probe.yml` 可手動查看原始欄位（--raw）。

2026-12-01 披薩監測時段與打烊後人流（使用者要求，依 pizza 指數「下班後加班叫餐」的原理）：
- 排程：新 workflow `.github/workflows/pizza-live.yml` 每小時 :53 執行 `WARHUB_COLLECTION_MODE=pizza python scripts/fetch_data.py`（入口 `fetch_data.pizza_quick_update`），只跑 `fetch_popular_times`；真的付費抓到新資料才重建 pizza／pizza_summary／pizza_index／pizza_events／bars／popular_times／venue_hours，寫 `pizza_updated_at`，並只檢查站長披薩異常通知（`alerts.run_pizza_notification`，規則同完整流程）。updated_at、WPI、歷史不動；提交前以 `scripts/pizza_merge.py` 只把這些欄位套到 origin/main 最新的 data.json（較舊的讀數不覆蓋）。與 Update data 共用 concurrency group update-data。資料提交不觸發 Vercel 部署（venue_hours.json 已加入 vercel-ignore-build 清單）。
- 付費間隔 `apify_interval`：華府 17:00–04:00 每 55 分鐘以上（約每小時）、白天有店營業約每 175 分鐘、十家依營業時間全部打烊時約每 150 分鐘（仍抓約兩次，看得到延後關門或提早開門）。`APIFY_MONTHLY_RUNS`=520（約 $3.9，免費 $5 內）。完整 2 小時流程也走同一規則，因此晚間付費抓取實際由 pizza-live 執行。
- 營業時間：`venue_hours_due`（來源不是 Apify 或超過 30 天）時同一 run 帶 placeDetails=true，`venue_hours.apply_apify_hours` 寫回 openingHours／permanentlyClosed／temporarilyClosed；Apify 沒回或看不懂的店保留舊時間並記 errors，不猜。SerpApi 程式與 venue-hours.yml 已移除，`SERPAPI_API_KEY` 可刪。2026-12-01 實測 10 家 Apify 營業時間與 SerpApi 舊值一致。
- 打烊後人流：Google 平常不為打烊的店給即時值（2026-12-01 實測三家打烊店皆為 null）。`apify_entries` 在依營業時間打烊、但 Google 仍給 >0 的即時值時保留該值（past_closing）；超過打烊 60 分鐘（AFTER_HOURS_GRACE，避開收店人員）或開門前標 after_hours，`build_shops` 狀態為 after_hours（除非比平常已達 busy／spike），`summarize` 視同偏忙並列 `after_hours` 名單，`pizza_hot_shops` 計入（仍需兩家或 EXTREME、連續兩輪才通知）。0 或缺值仍算打烊。前台標「打烊時間仍有人流」。
- 驗證：tests/test_popular_times.py（打烊後保留與寬限、時段間隔、每月營業時間、快速更新只寫披薩欄位、合併不回捲）、tests/test_venue_hours.py（Apify 營業時間、全部打烊判斷）。

2026-12-01 披薩接力觸發：GitHub 排程在此 repo 幾乎不觸發（pizza-live 的 :53 cron 上線 5 小時 0 次；Update data 也主要靠站長外部 cron-job.org 以 workflow_dispatch 約每 2–3 小時觸發）。改為 Update data 每輪結束（always）以 GITHUB_TOKEN dispatch `pizza-live.yml`（relay_minutes=175）：同一個 job 每 55 分鐘跑一次快速更新，直到時間到或下一輪 Update data 開新的接力（concurrency pizza-live-relay、cancel-in-progress）。cron 保留為單次備援（pizza-live-single 組）。接力與 Update data 不同組，因此 Update data 提交時先用 `pizza_merge.py save/apply` 把遠端較新的披薩欄位保留下來，不被本輪較舊的披薩資料蓋回。repo 為公開，Actions 等待時間不計費。

2026-12-01 披薩今日走勢（使用者選的優化）：前台 `pizzaHourlyChart` 以「店家日」畫圖：華府 06:00 到隔天 04:59 算同一天（`shopDayParts`，SHOP_DAY_START＝5），跨午夜的晚間讀數連成一張圖，午夜後的小時畫在 24–28、標示 0–4；平常值午夜後取隔天那一列（Google 常只給 6–23 點，缺就不畫）。圖下加一行「今天 N 次實測 · 最高 X%（HH:00，平常 Y%）」。讀數來自既有 hourly_24h（每次付費抓取一筆，晚間約每小時），不增加抓取。驗證：tests/test_frontend.cjs。

2026-12-02 披薩卡文案：有即時值的店全部偏冷清時標題寫「比平常冷清」而非「正常」；摘要依狀態寫「比平常冷清／沒有比平常忙（N 家偏冷清）／都在平常範圍內」；異常指數缺值時說明「要 2 家以上有即時值才算（目前 N 家）」。「什麼是披薩指數」第一次展開、之後預設收合（localStorage pz-explain-seen）。

2026-12-04 改用 compass（使用者選「改用 compass、維持免費」）：scraperlink 對免費帳號另有每月上限，2026-12-01 約第 8 次後每次 run 都 SUCCEEDED 但 log 為 `Free monthly limit reached.`、回傳 0 筆，舊程式當成正常而無即時值約兩天半。現況：
- `APIFY_ACTOR = compass~crawler-google-places`，輸入 `{placeIds, scrapePlaceDetailPage: true, maxReviews: 0, maxImages: 0, language: "en"}`，只查 data/venue_hours.json 中 kind=pizza 的 6 家（實測 10 家 $0.0602，6 家約 $0.036）；4 家酒吧不再查即時人流，前台依營業時間顯示「暫無即時人流」，且因 besttime_venues.json 沒有酒吧 venue_id，不會改走 BestTime 扣點。
- 付費時段 `apify_slot`：華府 18、20、22、0 時各一次（`APIFY_SLOTS_ET`，同時段 90 分鐘內不重跑），其他時間 `skipped=off_slot`／`slot_done` 不送請求；`APIFY_MONTHLY_RUNS=120`（約 $4.3，免費 $5 內）；`usage` 帶 `actor`，換 actor 時計數重新開始。白天沒有即時值是預期，不是故障。
- HTTP 200 但沒有 item → `error: "empty"`（警告 log）；有 item 但 place_id 對不上 → `error: "unmatched"`；兩者都沿用上一份、即時值照 90 分鐘過期，不當正常讀數。
- `pizza_traffic.compass_week`：`popularTimesHistogram {'Su': [{hour, occupancyPercent}], …}` → usual_week；列表在 23 之後出現的 0–2 時屬於隔天，放到隔天那一列；沒列的小時保持 None，0 保持 0。即時值仍是 `popularTimesLivePercent`／`popularTimesLiveText`。
- 營業時間：compass `openingHours` 為 `[{day, hours: '11 AM to 10 PM'}]`，`apply_apify_hours` 先轉成星期名對照，`parse_range` 接受 `to` 作為區間分隔；仍約每月寫回一次，只更新披薩店。
- 診斷：`apify-probe.yml` 新增 `last_log`（`apify_probe.py --last-log`）只讀該 actor 最近一次 run 的狀態、輸入、費用與 log 尾段，不新開 run、不花錢。
- 驗證：tests/test_popular_times.py（時段、跨午夜直方圖、空結果／對不上、換 actor 重新計數、compass 營業時間）。

2026-12-04 披薩即時來源健康檢查（使用者要求「避免以後一樣問題」）：
- `fetch_popular_times` 每次付費嘗試都記 `attempted_at`；失敗（http_*／例外／empty／unmatched）記 `error`、`errors_in_row`（連續次數）、`first_error_at`（這次中斷開始時間），成功時 `errors_in_row=0` 並清除錯誤欄位。`apify_slot` 以 fetched_at 與 attempted_at 較晚者判斷，失敗也用掉該時段，不在同一時段重複付費。
- `pizza_quick_update` 遇到失敗也寫回 data.json（popular_times 的次數與錯誤、重建的 pizza_summary），讓次數上限與錯誤紀錄都保存；只有 skipped 或完全沒有新嘗試才不寫。
- `fetch_data.pizza_source_issue` → `pizza_summary.source_issue`：連續 2 次失敗（kind=error，含 detail／since）、超過 26 小時沒有成功（stale）、monthly_cap、no_token。一次失敗不算（可能只是暫時）。從未跑過不算故障。
- 前台披薩卡有 source_issue 時顯示橘色「即時人流來源暫時異常，目前沒有即時數字」與開始時間（台灣時間），說明灰色長條是平常人潮；不顯示假數字。
- `scripts/collection_watchdog.py`（pizza-live 每輪執行）`check_pizza`：source_issue 出現時以 Telegram 私訊站長，新種類或新開始時間立刻送，同一問題每 12 小時最多一次；問題消失就清除。約每 20 小時讀一次 Apify `GET /v2/users/me/limits`（唯讀、不花錢）存到 data/watchdog.json `apify_usage`，本月用量 ≥80% 時每月提醒一次。讀不到用量不算警告。`WARHUB_NO_NOTIFY` 關閉訊息。
- 驗證：tests/test_popular_times.py（失敗計數與時段、source_issue 規則、快速更新保存失敗）、tests/test_collection_watchdog.py（提醒頻率、用量提醒每月一次、讀不到不警告）。

2026-12-05 依時段加權的整體判讀（使用者要求：重點是下班後、比平常多，不是單純高峰）：`pizza_traffic.summarize` 依讀數的美東小時分 `window`：`meal`（11–13、17–19 時，權重 0.5）、`late`（22–04 時，1.5）、其他 `evening`（1.0）。`index`＝各店「高於平常的百分點 × 該店讀數時段權重」的平均，上限 100；平常值缺的店不計。`level`：只有 1 家 busy／spike／after_hours 時最多 `busy`；`spike` 需 2 家以上同時偏高，`meal` 時段需 2 家以上 `spike` 或 3 家以上偏高（2025-06-12 晚上 7 點「幾乎每家都比平常忙」的案例屬多店同時）。`hot_count` 記偏高店數。單店 `status`、`spike_events` 與 Telegram 規則（2 家或 EXTREME、連續兩輪）不變。前台：雷達摘要標出用餐尖峰／深夜與判讀原因，只有 1 家時橘色；首頁警報條只在整體 `spike` 時寫「披薩爆單」，整體 `busy` 時寫「披薩店偏忙」。第一次 compass 實測（2026-12-04 18:27 ET，Domino's 200%、其他店正常或冷清）由舊規則的 spike／23.3 改為 busy／11.7。驗證：tests/test_pizza_traffic.py TimeWeightTests、tests/test_frontend.cjs。

2026-12-05 判讀補強（使用者同意研究後的建議 1、2、3、6、7）：
- 連續兩輪：`pizza_traffic.confirm_level(summary, previous_summary)`。`summarize` 的結果存成 `raw_level`；這一輪達到 `spike`，但上一輪（3 小時內，CONFIRM_GAP）不是 `spike` 時，`level` 改為 `busy`，並標 `confirming=True`。同一輪重算（`queried_at` 相同，例如完整更新接在快速更新之後）沿用 `prev_raw_level`／`prev_queried_at`，判斷不變。`fetch_pizza` 的兩個呼叫點都傳入前一份 `pizza_summary`。Telegram 本來就是兩輪，規則不變。
- `context`：依讀數的美東日期，`holiday`（美國聯邦假日，`us_federal_holiday`，不處理補假）、`weekend`、`friday_night`（週五 17 點起）。只加註，不改分數。
- `thin`：有即時值的店 1～2 家（THIN_LIVE=3）。前台不寫「正常」，改為「資料不足」與「家數太少，還不能說一切正常」。
- `data_quality` 標籤改為「Google 熱門時段（披薩店）」「酒吧人流」；酒吧 `not_configured` 的說明改為「為節省費用不查即時人流；網頁依 Google 營業時間顯示是否營業」。
- 驗證：tests/test_pizza_traffic.py ConfirmAndContextTests、tests/test_frontend.cjs。

2026-12-05 異常紀錄 `pizza_log`（data.json 內，最多 60 筆，LOG_LIMIT）：`pizza_traffic.update_log` 只收 `raw_level` 為 busy／spike 的查詢輪，以 `queried_at`（原觀測時間）為鍵；同一輪重算時取代該筆，並保留 `review`。每筆存 `level`（顯示的等級）、`raw_level`、`index`、`window`、`context`、`live`、`shops`（偏高的店：name／busyness／pct／status）與 `review`（事後核對結果，程式不自動填，預設 null）。`fetch_pizza(..., previous_log)` 的兩個呼叫點都帶入前一份 `pizza_log`；mock 或回傳沒有 log 時，沿用前一份。前台 `renderPizzaLog`：披薩卡「最近異常紀錄」收合區，新的在上，顯示最近 10 筆（台灣時間、華府時間、時段標籤、等級、店家與百分比）。空的時候寫「2026-12-05 起開始記錄」。驗證：tests/test_pizza_traffic.py LogTests、tests/test_frontend.cjs。

2026-12-05 花費控管與舊值修正（使用者同意的優化 1、2）：
- 舊值修正：Update data 提交前的 `pizza_merge.py apply` 改用 `--newer-only`，遠端披薩讀數（`popular_times` 的 `fetched_at`, `attempted_at`）要「嚴格較新」才套用。原本讀數相同也會套回，導致完整更新已依 FEED_MAX_AGE 過期的即時值被蓋回（12/5 華府 00:10 的 3／0／0 在台灣下午仍顯示為即時）。pizza-live 自己的套用維持「不比遠端舊就套用」。驗證：tests/test_pizza_merge.py。
- 花費控管 `fetch_data.apify_budget(now, reading)`：讀 data/watchdog.json 的 `apify_usage`（collection_watchdog 改為約每 4 小時讀一次，唯讀免費）。本月進度線 = 0.9 × 上限 × 已過天數／當月天數 + $0.25；花費超過進度線 → `mode=saving`，只跑 `APIFY_PRIORITY_SLOTS_ET`（華府 22、0 時，深夜加權最重），其他時段 `skipped=budget_saving`；達上限 95% → `mode=stop`、`skipped=budget_stop`（列為 source_issue，通知站長）。讀數不是本月的或缺值就不套用，只剩 `APIFY_MONTHLY_RUNS` 上限。結果存 `popular_times.budget {used_usd, limit_usd, pace_usd, projected_usd, mode, checked_at}`；`projected_usd` 是本月平均速度推到月底（前兩天以 2 天計）。
- 顯示：資料來源頁的披薩說明加上本月已用金額、月底預估與目前模式。披薩卡 `pizzaScheduleNote` 顯示資料已過幾小時與下一次查詢的台灣時間；saving 時只列 22、0 點，stop 時改說暫停到下個月。
- 驗證：tests/test_popular_times.py BudgetTests／SpendPaceTests、tests/test_frontend.cjs。
- 前端保險 `expireStalePizza(json)`（index.html，載入資料時執行）：店家即時值的 `recorded_at`（沒有就用 `pizza_summary.queried_at`）超過 90 分鐘或沒有時間，就把 busyness 等欄位清成 null、狀態改 `baseline_only`（有平常人流時）；全部過期時 summary 改為 `baseline_only`、level／index 清空，首頁警報條不會用舊值。和後端 FEED_MAX_AGE 同規則，防存檔或合併出錯。驗證：tests/test_frontend.cjs。
