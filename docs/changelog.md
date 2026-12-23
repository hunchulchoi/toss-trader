# Toss Trader 변경 이력

기능이 코드에 들어온 날짜다. 운영 반영은 항목에 따로 적는다.
새 항목이나 기존 항목의 추가 기록에는 `- 기록 시각: YYYY-MM-DD HH:MM KST`를
쓴다. 배포 시각이 다르면 실제 배포 시각을 별도로 쓴다.
매매 권고 아님.

## 2026-12-23

### 장 시작 전 봉 청산 제외와 패널 `vsPrevClose`·첫 봉 누락 수정

- **장 시작 전 봉으로 체결되던 결함**: Toss 1분봉은 완료 시각으로 찍히므로 09:00:00 봉은 08:59~09:00 구간이다. `cycle.py` 청산 경로가 `market_open_at <= bar.timestamp`로 이 봉을 포함해, 2026-12-23 09:00 사이클에서 Hermes `011200` `dust-cleanup` 매도가 거래량 0인 09:00 봉 시가 23,650원으로 체결됐다(09:01 봉 시가 23,750원). 청산·대기 체결·stop 판정 모두 `market_open_at` 이후 봉만 본다. 해당 체결은 장부에 그대로 둔다
- **패널 `vsPrevClose` 0.0000**: `market_context.py`가 최신 일봉을 전일 종가로 써서, 당일 일봉이 이미 저장된 종목은 자기 자신과 비교됐다. 2026-12-22 마감 패널의 `097800`·`025560`·`121440`·`000500`·`002990`이 0.0000으로 나갔다(`097800`은 전일 종가 2,340원 대비 약 -11.5%). 영업일 이전 일봉만 전일 종가로 쓴다
- **패널 감시종목 첫 봉 누락**: 최근 400봉만 읽어 15:30 이후 봉이 쌓인 종목은 09:01 봉이 잘려 09:02 시작 389봉으로 집계됐다(DB에는 09:01 봉 존재). 조회 한도를 800으로 올렸다
- 검증: 단위 테스트 518건 통과(신규 2건은 수정 전 실패 확인), 수정 파일 `ruff check` 신규 0건(커밋 `8b67ff2`)
- 기록 시각: 2026-12-23 12:42 KST
- 배포 시각: 2026-12-23 12:36 KST Infisical prod(`--no-deps`)로 `toss-trader-automation-1`만 재빌드·재생성(12:35 사이클 종료 후, 12:40 사이클 전). `Running=true`, `health=healthy`, `RestartCount=0`, `TRADING_ENABLED=false`, `/healthz` 200, 컨테이너 내 `cycle`·`market_context` 체크섬이 저장소와 일치
- 배포 후 확인: 12:40 Rule·Hermes 1m 사이클 모두 `succeeded`(실패 0건), 두 장부 plan 11건의 `exit_evaluated_through`가 12:40으로 갱신됐다
- 2026-12-22 배포분 실동작 확인(12:30 기준, 운영 DB 읽기 전용): 예약한 `dust-cleanup` 7건 모두 SELL 체결, 11:50 패널 성공(skeptic `gemini-4-neon` 응답, 약 103k 토큰·2분 41초, 실패 로그 0건), 사이클 실패 0건
- 미확인: 장 시작 봉 제외는 다음 거래일 첫 사이클, 패널 수정은 2026-12-23 15:40 마감 패널에서 실동작 확인이 필요하다. `opened_at` 이후 봉 필터와 `min-trade-risk`는 오늘 장중 신규 진입·stop 발동이 없어 실행되지 않았다
- 남은 항목: 10:00 사이클 116~124초, 강제 SELL에도 `hermes_trade` 호출(오늘 5건 약 37k 토큰), 11:50 n8n 트리거와 5분 사이클 동시 시작. 2026-12-23 03:03 KST 호스트 재부팅 원인은 확인하지 않았다(전 컨테이너 03:04 재기동, 정상)
- 기록 시각: 2026-12-23 12:42 KST

### `toss.dgst.me` 초기 로딩 단축과 로더 추가

- 원인: 세 화면(`/`, `/cycles`, `/hermes`)이 모두 전체 `/api/timeline`(약 16MB, 압축 1.1MB, 응답 5~8초)을 받았다. 대부분이 첫 화면에 쓰지 않는 전 기간 1분봉(7.4MB)과 사이클별 종목 상태(8.9MB)이고 거래일마다 늘어난다. 서버에서는 일자별 장부 계산이 날짜마다 전체 mark·cycle을 다시 훑었다
- 수정: `/api/timeline?view=ledger|minute|hunter|cycles|hermes`(`date=YYYY-MM-DD`)를 추가해 화면별로 필요한 것만 조회한다. 1분봉은 1MIN 탭에서, Hunter 성과는 첫 화면 표시 뒤에 선택한 날짜만 받고, `/cycles`는 날짜별로 조회한다. 장부 mark는 종목·일자별 마지막 63개만 읽는다. `view` 없는 기존 응답은 유지한다
- 로더: 세 화면에 첫 로딩·새로고침 로더, 1분봉·Hunter 패널에 개별 로더를 넣었다. 30초 자동 갱신에는 띄우지 않는다. 캐시된 이전 JS·CSS와 섞이지 않게 asset URL에 버전을 붙였다
- 측정(브라우저, 데이터 표시까지 각 1회): 운영 이전 버전 `/` 8.0초, `/cycles` 5.0초, `/hermes` 5.0초. 새 코드를 로컬에서 운영 DB 읽기 전용으로 띄워 0.8초, 0.4초, 0.3초
- 검증: 운영 데이터로 이전·새 응답 내용 일치 확인, 단위 테스트 520건, Playwright 10건 통과, 수정 파일 `ruff check` 0건. `Hermes 판단 rationale` 브라우저 테스트는 기본 날짜가 오늘이라 실패하던 것을 날짜 선택으로 고쳤다
- 배포: 2026-12-23 14:28 KST `timeline`만 재빌드·재생성했다. `healthy`, 재시작 0회, `TRADING_ENABLED=false`, 수정 파일 10개 체크섬 일치, 다른 컨테이너 변동 없음. 롤백 이미지 `toss-trader-timeline:rollback-20261223`
- 배포 후 측정(`https://toss.dgst.me`, 브라우저 3회): `/` 0.6~1.1초, `/cycles` 0.4초, `/hermes` 0.2~0.3초, 1MIN 탭 0.2초, 콘솔 오류 0건
- 기록 시각: 2026-12-23 14:28 KST

## 2026-12-22

### 2주 점검 후속 수정 5건 (진입 전 봉 손절·자투리 매수·패널 Gemini·Toss 토큰 경합·KRX 오류 원인)

- **진입 전 봉으로 손절하던 버그**: `cycle.py` 청산 판정이 장 시작부터의 1분봉 전체를 훑어, 장중에 연 포지션이 진입 전 봉의 저가로 손절됐다. 2026-12-14 `082740`(10:05 매수 1주)은 09:00 봉으로 발동해 09:01 시가 26,800원에, 2026-12-16 `142210`(10:05 매수 59주)은 09:01 봉으로 발동해 09:02 시가 5,520원에 팔렸다. 매도 시점 시세는 각각 약 27,700원·5,610원이었다. stop·target·trailing 판정과 high-water mark 갱신을 `opened_at` 이후 완결 봉으로 한정했다. 두 체결은 장부에 그대로 둔다(커밋 `e1ea189`)
- **자투리 매수 차단**: open heat(Rule 6%)나 현금이 거의 찬 상태에서 남은 자투리로 1주씩 샀다(2026-12-21 이후 신규 BUY 9건 중 8건, 최소 2,126원). Hermes는 10종목 한도를 채웠고 그중 4종목이 1주다. 실거래 정책은 모든 한도 적용 뒤 planned heat가 1회 위험 예산의 25% 미만이면 `min-trade-risk`로 건너뛴다. 고가주 1주가 위험 단위를 채우는 경우는 유지하고, shadow 정책은 변경 없다. `docs/paper-cycle-flow.md` 한도 표를 v3 값(Rule 1.5%/6%/3%, Hermes 3%/12%/6%)으로 고쳤다(ADR-018, 커밋 `6e5369d`)
- **패널 Gemini 빈 응답**: `daily-panel-llm` 프록시의 `gemini-4-neon` 호출이 thought 토큰으로 `maxOutputTokens` 8,192를 다 써 `Gemini API response contained no text`로 2주간 27회 실패했다(패널 13건은 Anthropic 대체로 모두 완료). 프록시가 `thinkingLevel=low`를 보내고, 빈 응답 오류에 `finishReason`을 붙인다. 실제 패널 프롬프트 재현 9회(independent 5, review 4) 모두 정상 응답했다(커밋 `1198a4b`)
- **Toss 토큰 경합**: 토큰을 새로 발급하면 같은 client의 이전 토큰이 폐기되어 동시에 도는 사이클 프로세스가 서로의 토큰을 무효화한다. 2026-12-15 11:50 Rule 1d가 `401 token-revoked` 3연속으로 부분 실패해 Hermes 1d와 중간 패널이 빠졌다. 인증 재시도를 2회에서 4회로 늘리고 대기(0.35·1.0·2.5초)에 jitter를 넣었다(커밋 `2fddff2`)
- **KRX 순위 조회 실패 원인 표시**: 2026-12-18 08:35~09:20 여섯 사이클이 `krx daily rankings unavailable`만 남겨 원인을 알 수 없었다. 오류에 예외 클래스명을 붙인다(`... unavailable (TimeoutError)`). 외부 장애 자체는 코드로 막지 못하고, 실패 시 신규 BUY 차단(fail-closed)은 그대로다(커밋 `394c6d4`)
- 검증: 단위 테스트 514건 통과, 수정 파일 `ruff check` 0건
- 기록 시각: 2026-12-22 18:36 KST
- 배포 시각: 2026-12-22 18:37 KST Infisical prod(`--no-deps`)로 `toss-trader-automation-1`만 재빌드·재생성. `Running=true`, `health=healthy`, `RestartCount=0`, `TRADING_ENABLED=false`, `/healthz` 200, 컨테이너 내 `cycle`·`setup_screening`·`llm`·`automation`·`client`·`krx_openapi` 체크섬이 저장소와 일치. 새 컨테이너의 `GeminiAnalyzer`로 같은 패널 프롬프트를 재현해 `thinking_level=low`는 정상 응답, 미설정은 `finishReason=MALFORMED_FUNCTION_CALL`로 실패함을 확인했다
- 미확인: 장 마감 후 배포라 손절·자투리 차단·토큰 재시도는 다음 거래일(2026-12-23) 사이클, 패널은 11:50 실행에서 실동작 확인이 필요하다. `pit-collector`는 재배포하지 않아 Toss 재시도 변경이 반영되지 않았다
- 남은 항목: 패널의 gpt·grok 역할은 2주간 52건 모두 Anthropic 대체였다(Cursor CLI 호출이 한 번도 성공하지 않음, `hermes` 컨테이너 쪽). Telegram bot token은 Infisical 값과 가동 중 Alertmanager 값이 여전히 같아 재발급 전이다. `compose.yaml`의 `hermes-analysis` 이미지 태그 변경(`20261221`)은 이 작업과 무관한 미커밋 변경이라 건드리지 않았다
- 기록 시각: 2026-12-22 18:39 KST
- 배포 후 확인: 새 컨테이너에서 PostgreSQL 로더로 두 장부의 plan 19건과 1분봉을 읽어 `opened_at` 이후 봉 필터가 오류 없이 동작함을 확인했다(당일 진입 5건만 봉 수가 줄어듦). 2026-12-15 11:50:01에 Rule 1d와 Rule·Hermes 1m 사이클이 동시에 시작한 기록으로 토큰 경합의 겹침을 확인했다
- 미해결(이번에 발견, 미수정): trailing stop이 같은 세션의 뒤쪽 고가로 올라간 뒤에도 그 세션의 앞쪽 봉 저가를 새 stop으로 다시 판정한다. 한 세션 안에서 저가 뒤에 trailing 폭(최소 6% 또는 2×ATR) 이상 반등해야 발동하므로 드물지만, 발동하면 앞쪽 봉 시가로 체결되는 같은 유형의 결함이다. 봉 단위로 "이미 판정한 시각"을 저장해야 해서 스키마 변경이 필요하다
- 기록 시각: 2026-12-22 18:43 KST

### trailing stop 봉 단위 1회 판정(`exit_evaluated_through`)과 1주 자투리 포지션 정리 예약

- **trailing stop 결함 수정**: 위 "미해결" 항목을 고쳤다. `paper_v2_position_plans.exit_evaluated_through`(nullable `TIMESTAMPTZ`)에 마지막으로 판정한 1분봉 시각을 저장하고, 사이클은 그 뒤의 봉만 시간순으로 본다. 각 봉은 그 봉 이전까지의 stop으로 stop·target을 판정한 다음에 고가로 trailing을 올린다. 뒤쪽 고가로 올라간 stop이 같은 세션 앞쪽 저가에 적용되지 않는다(ADR-018 보강, 커밋 `d9a3e5c`). 단위 테스트 515건 통과
- 배포 시각: 2026-12-22 18:53 KST Infisical prod(`--no-deps`)로 `toss-trader-automation-1`만 재빌드·재생성. `health=healthy`, `RestartCount=0`, `TRADING_ENABLED=false`, `cycle`·`paper`·`models`·`execution` 체크섬 일치
- 스키마 변경 시각: 2026-12-22 18:54 KST 새 컨테이너에서 장부 schema init을 `lock_timeout=5s`로 한 번 실행해 컬럼을 추가했다(사전 확인: 테이블 lock 0건, idle-in-transaction 0건). 두 장부 plan 19건을 `PostgresPaperLedger`로 다시 읽었고, tracking `UPDATE`를 값이 바뀌지 않게 실행해 PostgreSQL에서 동작을 확인했다(Rule `097800`의 watermark만 `opened_at`으로 설정됨, 판정 범위는 동일). `timeline`·`paper-mcp`·`metrics`는 재배포 없이 정상 응답
- **1주 자투리 포지션 정리 예약**: 사용자 승인에 따라 1주이면서 최소 거래 위험 미만인 7개 포지션에 `mark_v2_exit_pending(reason="dust-cleanup")`를 2026-12-22 18:54 KST에 걸었다. Rule `025560`·`317400`·`097800`, Hermes `121440`·`002990`·`011200`·`317400`. 다음 거래일 첫 사이클이 첫 세션 봉 시가로 `setup-v2.3 dust-cleanup` SELL을 만들고 RiskManager를 거친다. fill·plan을 직접 쓰거나 지우지 않았다. Rule `181710`(1주, 위험 단위 충족)·`068270`, Rule `121440`(3주)·Hermes `052460`(4주)은 그대로 둔다
- 미확인: 매도 체결과 trailing 판정은 2026-12-23 장중에 실동작 확인이 필요하다. 정리 후에도 Rule은 open heat 여유가 최소 거래 위험보다 작고 Hermes는 현금이 약 5만원이라 신규 BUY는 거의 나오지 않는다(슬롯만 확보)
- 기록 시각: 2026-12-22 18:54 KST

### 일일 패널에서 Cursor CLI 제거

- `automation/hermes-panel-runner.py`가 더 이상 `cursor-agent`를 실행하지 않는다. quant(`gpt` 키)는 Anthropic `claude-sonnet-5-5`, skeptic(`grok` 키)은 Gemini `gemini-4-neon`, Risk(`gemini` 키)는 Gemini `gemini-3.8-flash`를 직접 호출하고 실패 시 상대 provider로 넘어간다. stage 이름(`independent:gpt` 등)은 저장 이력 때문에 유지한다. 제거 전 2주간 quant·skeptic 의견 52건은 이미 모두 API 대체 결과였다(ADR-019, 커밋 `ef3e2ff`)
- 분석가 프롬프트에서 호출할 수 없는 도구 지시(`toss_paper_panel_evidence`, 공식 웹 검색)를 빼고 "도구 없음, 생략 사실은 judge에게 넘김"으로 바꿨다. 제한 검색 규칙은 judge 프롬프트에만 남는다. runner의 Gemini 직접 호출에도 `thinkingLevel=low`를 넣었다. 토큰 사용량 표시의 `Cursor CLI` 태그를 지웠다
- 검증: 단위 테스트 516건 통과, 수정 파일 `ruff check` 0건. `hermes` 컨테이너에서 새 runner로 세 분석가를 짧은 프롬프트로 한 번씩 호출해 `anthropic/claude-sonnet-5-5`, `gemini/gemini-4-neon`, `gemini/gemini-3.8-flash` 응답을 확인했다
- 기록 시각: 2026-12-22 19:04 KST
- 배포 시각: 2026-12-22 19:04 KST `hermes` 컨테이너의 `/opt/data/scripts/toss-trader-daily-panel.py`를 새 runner로 교체(소유자 `1000:1000`, `755`, 저장소 파일과 체크섬 일치, 기존 파일은 같은 폴더에 `.bak-20261222`로 보관). 빈 대기열에서 runner 실행이 exit 0으로 끝남을 확인했다. Infisical prod(`--no-deps`)로 `toss-trader-automation-1`만 재빌드·재생성: `health=healthy`, `RestartCount=0`, `TRADING_ENABLED=false`, `automation.py` 체크섬 일치
- 미확인: 실제 패널 프롬프트로 세 분석가가 도는 것은 2026-12-23 11:50 패널에서 확인이 필요하다. `hermes` 이미지의 `cursor-agent` 바이너리와 `/root/.cursor` 마운트는 이 저장소 밖이라 그대로 있다. Hermes cron 작업은 바꾸지 않았다
- 기록 시각: 2026-12-22 19:05 KST

### `main` 푸시와 나머지 서비스 정합 배포

- 2026-12-22 19:20 KST `main`을 `origin/main`에 푸시했다(`9daf1ab..fa61ea2`, 29커밋, force 없음)
- 배포 시각: 2026-12-22 19:21 KST Infisical prod(`--no-deps`)로 `pit-collector`·`metrics`·`timeline`·`paper-mcp`를 재빌드·재생성해 `automation`과 같은 `main` 코드로 맞췄다(`paper-mcp`는 8주, `timeline`은 2주 전 이미지였다). 네 컨테이너 `Running=true`, `RestartCount=0`, `TRADING_ENABLED=false`, health가 있는 세 서비스 `healthy`, `client`·`paper`·`models`·`cycle` 체크섬 일치
- 확인: `pit-collector` 시작 수집 성공(universe 28,781행, event 727행, flow 실패 0건), `timeline` `/api/timeline` 200, `metrics` 지표 노출과 Prometheus target `up`, `paper-mcp` `/healthz` `tools: 4`
- 제외: `hermes-analysis`·`prometheus`·`alertmanager`는 코드 변경이 없어 재생성하지 않았다. `compose.yaml`의 `hermes-analysis` 이미지 태그 미커밋 변경은 푸시에 포함하지 않았다
- 기록 시각: 2026-12-22 19:23 KST

## 2026-12-11

### 주간 점검 후속 수정 4건 (수집 단계 분리·Hermes 단독 보유 캔들·장부 지표·어드바이저 거부 유지)

- **PIT 수집 단계 분리 및 실패 알림 구체화**: `run_pit_collection`(`pit_collector.py`)이 유니버스(DataGo)·이벤트(OpenDART)·수급(KIS)을 각각 독립 실행하고, 실패 단계가 있으면 나머지 단계를 마친 뒤 `PitCollectionStageError`로 올린다. 기존 10분 간격·최대 3회 재시도와 `TossTraderPitCollectionFailure` Alertmanager→Telegram 알림 경로는 유지하되, 알림 본문에 실패 단계와 완료 단계(행 수)를 적는다. 단계 오류와 함께 발생한 KIS 부분 실패도 `TossTraderKisFlowFailure`로 보고한다
- **Hermes 단독 보유 종목 캔들 수집**: 공유 Rule 스냅샷에 없는 Hermes 보유 종목은 Hermes 사이클이 캔들을 수집하지 않아, 유니버스 폴백 기간(2026-12-09~12-11) 대한항공(`003490`) 1분봉이 11:50·15:40 일봉 사이클 시점에만 갱신됐다. `_collect_held_snapshot_candles`(`cli.py`)가 해당 종목을 사이클 시작 시 직접 수집하고, 실패는 종목 `error`로 남긴다
- **장부 지표를 활성 포트폴리오로 한정**: `toss_trader_paper_*` 지표가 아카이브 장부까지 합산해 `available_cash`가 `-2,632,595`로 나오던 문제를 고쳤다. `rule`·`hermes`만 집계하고 `portfolio` 라벨을 붙였다(`fills_total`, `available_cash_krw`, `deployed_cash_krw`, `position_quantity`). Grafana `toss-trader` 대시보드 해당 패널 범례를 `{{portfolio}}`로 바꿨다
- **어드바이저 거부 유지**: 2026-12-07 Hermes가 `296640` 진입을 `LIQUIDITY_TOO_THIN`으로 두 번 거부한 뒤 같은 `signal_id`를 세 번째 사이클에 승인했다. 비자문(non-advisory) BUY는 같은 `signal_id`에 기존 `Hermes 거부` 기록이 있으면 어드바이저를 다시 호출하지 않고 `Hermes 거부: 이전 거부 유지 — …`로 거부한다. 이 유지 거부는 사이클 특이사항 Telegram에 반복 통지하지 않는다. SELL·Hunter 자문 경로는 변동 없음
- 검증: 단위 테스트 508건 통과, 수정 파일 `ruff check` 0건(커밋 `b1b5737`, `b0853e2`, `2895307`)
- 기록 시각: 2026-12-11 16:15 KST
- 배포 시각: 2026-12-11 16:16 KST Infisical prod(`--no-deps`)로 `toss-trader-pit-collector-1`·`toss-trader-automation-1` 재빌드·재생성, 부재 상태였던 `toss-trader-metrics-1` 신규 생성. 세 컨테이너 `Running=true`, `RestartCount=0`, `TRADING_ENABLED=false`, `automation`·`metrics` `healthy`, 수정 6개 모듈 SHA-256 일치, automation `/healthz` 200. `pit-collector` 기동 수집 성공(유니버스 28,785행, 이벤트 792행, 수급 신규 0행·실패 0). `metrics` 출력이 장부와 일치(`available_cash` rule 585,203.07 / hermes 36,432.51). Grafana 프로비저닝 사본(`/mnt/dgst/conf/lpg-stack/grafana/provisioning/toss-trader/toss-trader.json`)을 저장소 대시보드와 동기화
- 미확인: 장 마감 후 배포라 Hermes 단독 보유 캔들 수집과 어드바이저 거부 유지는 다음 거래일(2026-12-14) 사이클에서 실동작 확인이 필요하다. `metrics:9108`을 스크레이프하는 Prometheus는 가동 중이지 않다(compose `prometheus` 서비스 부재)
- 기록 시각: 2026-12-11 16:19 KST

### Toss Prometheus(`toss-trader-prometheus-1`) 재가동

- 원인: compose `prometheus` 서비스 컨테이너가 없어 `metrics:9108`을 수집하는 주체가 없었다. `TossTraderCycleStale`·`TossTraderDailyLossLimit` 등 Prometheus 기반 알림과 Grafana Prometheus 패널이 동작하지 않는 상태였다(중단 시점은 확인하지 못함)
- 배포 시각: 2026-12-11 16:21 KST Infisical prod(`--no-deps`)로 `prometheus`만 빌드·생성(기존 `toss-trader_prometheus-data` 볼륨 사용). `Running=true`, `RestartCount=0`, 스크레이프 대상 `metrics:9108` `up`, Alertmanager `alertmanager:9093` 연결, `toss_trader_paper_available_cash_krw{portfolio}` 조회 정상
- 미조치: Alertmanager 로그에 평문으로 남은 Telegram 봇 토큰은 Infisical 값과 가동 중 값의 해시가 동일해 아직 교체되지 않았다. 교체 후 `alertmanager` 재생성이 필요하다
- 기록 시각: 2026-12-11 16:23 KST

### DataGo 주식시세 엔드포인트를 `GetStockSecuritiesInfoService_V2`로 전환

- 원인: 공공데이터포털 `1160100/service/GetStockSecuritiesInfoService/getStockPriceInfo`가 2026-12-08부터 `HTTP 403`, 2026-12-09 18:30 KST 수집부터 `HTTP 400`(`NO_OPENAPI_SERVICE_ERROR`, 코드 12 "해당 오픈API 서비스가 없거나 폐기됨")을 반환했다. `run_pit_collection`은 유니버스 수집을 가장 먼저 수행하므로 OpenDART 이벤트와 KIS 수급 수집까지 함께 중단됐고(마지막 정상 수집 2026-12-08 03:06 KST), 이벤트 캘린더 미갱신으로 유니버스 갱신이 2026-12-09~12-11 매 사이클 실패(`candidate PIT data incomplete ...: missing:event-calendar`, `krx daily rankings unavailable`)해 보유 종목만 스캔하는 폴백(`newBuysAllowed=false`)으로 3세션 동안 신규 매수가 차단됐다
- 수정: `DATAGO_PRICE_URL`(`official_data.py`)을 `https://apis.data.go.kr/1160100/GetStockSecuritiesInfoService_V2/getStockPriceInfo_V2`로 교체했다. 기존 서비스 키로 실호출해 응답 필드, 배타 상한 `endBasDt`, 10,000행 페이지네이션이 기존과 동일함을 확인했다. DB `source` 라벨(`data.go.kr:GetStockPriceInfo`)은 유지했다. 단위 테스트 502건 통과, `ruff check` 0건(커밋 `34f9525`)
- 배포 시각: 2026-12-11 16:05 KST Infisical prod(`--no-deps`)로 `toss-trader-pit-collector-1`만 재빌드·재생성. `Running=true`, `RestartCount=0`, `TRADING_ENABLED=false`, 컨테이너 내 `official_data.py` SHA-256 일치. 기동 직후 수집 성공(유니버스 28,785행, 이벤트 2,779행, KIS 수급 1,660행 `AVAILABLE_FIRST_OBSERVED`, 실패 0). 타 컨테이너 변경 없음
- 한계: KIS 수급 2026-12-08~12-10 세션(각 415종목)은 2026-12-11 16:05 KST에 처음 관측돼 `available_at`이 그 시각이다. 해당 세션의 당시 시점 PIT 표본으로는 쓸 수 없다. 유니버스 갱신 복구는 장 마감 후 배포라 다음 거래일(2026-12-14) 08:35 KST 사이클에서 확인이 필요하다
- 기록 시각: 2026-12-11 16:08 KST

## 2026-12-08

### PostgreSQL `market_symbols` 락 누적·커넥션 누수 및 타임라인 타임아웃 수정

- 원인: `toss-trader-pit-collector-1`(`OfficialDataRepository`)의 장수 `psycopg` 연결이 `autocommit=False` 상태로 `flow_collection_symbols()` 조회 후 외부 API 오류(`HTTP 403`)를 만나 `idle in transaction` 상태로 `market_symbols` `AccessShareLock`을 계속 점유했다. 동시에 5분 주기 `run-paper-cycle` 등이 초기화마다 `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`를 무조건 실행해 `AccessExclusiveLock` 대기열이 22개 이상 누적되고 `GET /api/timeline`까지 10초 `statement_timeout`으로 실패했다
- 수정: `_PostgresConnectionAdapter`(`official_data.py`)에서 실제 `psycopg` 연결에 `autocommit=True`를 켜고 `with self._connection:` 쓰기 블록에서만 명시적 `transaction()`을 사용하도록 변경해 읽기 조회가 `idle in transaction`을 남기지 않게 했다. 또한 `repository.py`에 `postgres_add_column_if_missing_sql()`을 추가하고 5개 PostgreSQL 저장소(`repository.py`, `official_data.py`, `paper.py`, `cycle_state.py`, `universe.py`)의 `ALTER TABLE`을 `information_schema.columns` 사전 확인 기반 `DO $$` 블록으로 감싸 기존 스키마에서 `AccessExclusiveLock`을 요청하지 않도록 수정했다. 단위 테스트 502건 통과
- 배포 시각: 2026-12-08 13:27 KST Infisical prod(`--no-deps`)로 `toss-trader-pit-collector-1`, `toss-trader-automation-1` 재빌드·재생성(`TRADING_ENABLED=false`, `automation` `healthy`). `pit-collector`의 `HTTP 403` 재발 직후에도 세션 상태 `idle`, 미승인/`AccessExclusiveLock` 0건, `GET /api/timeline` HTTP `200`(`1.49s`) 확인
- 기록 시각: 2026-12-08 13:28 KST

## 2026-12-04

### `pit-collector` 데몬 오류 재시도를 10분 간격·최대 3회로 제한

- 원인: `serve_pit_collector`(`pit_collector.py`)가 외부 API 연결 타임아웃 등 일시 오류 시 고정 300초 간격으로 횟수 제한 없이 재시도해, KIS OpenAPI 게이트웨이 장애 시 약 6분 30초마다 `TossTraderPitCollectionFailure` firing/resolved 알림이 반복됐다
- 수정: 기본 재시도 대기를 `error_retry_delay=600.0`(10분)으로 늘리고 `max_error_attempts=3`을 도입했다. 3회 연속 실패하면 현재 실행 주기의 재시도를 중단(`retries_exhausted: true`)하고 실패 카운터를 초기화한 뒤 다음 정기 수집 시각(`00:10`/`18:30 KST`)까지 대기한다(`restart: unless-stopped` 크래시 루프 방지). `once=True` 단일 실행 모드의 즉시 예외 전파 동작은 유지했다. 단위 테스트 500건 통과, `ruff check` 0건(커밋 `b059aec`)
- 기록 시각: 2026-12-04 19:58 KST
- 배포 시각: 2026-12-04 20:14 KST Infisical prod(`--no-deps`)로 `toss-trader-pit-collector-1`만 재빌드·재생성. `Running=true`, `RestartCount=0`, `TRADING_ENABLED=false`, 컨테이너 내 `pit_collector.py` SHA-256 일치 확인(타 컨테이너 변경 없음)
- 기록 시각: 2026-12-04 20:14 KST

### 일일 패널 Judge/Macro 호출을 `automation` 내부 프록시(`/workflow/daily-panel-llm`)로 전환

- 원인: Hermes 0.23.6의 크론 스크립트 보안 필터(`build_subprocess_env`, GHSA-rhgp-j443-p4rf)가 `terminal.env_passthrough`에서도 `ANTHROPIC_API_KEY`·`GEMINI_API_KEY`를 차단해, 11:50·15:40 패널에서 `gemini`가 Cursor로 폴백되고 `judge:hermes`가 구 Codex CLI로 떨어지며 `exit 1` 실패했다
- 수정: Hermes 보안 정책을 유지한 채 `automation.py`에 내부 전용 `/workflow/daily-panel-llm`(중복 audit 제외)을 추가하고, `automation/hermes-panel-runner.py`가 크론 샌드박스에서 API 키가 없을 때 자동으로 `http://toss-trader-automation:8088/workflow/daily-panel-llm`을 호출하도록 변경했다(최후 CLI 폴백도 `anthropic` 프로바이더로 교체). 단위 테스트 497건 통과, `ruff check` 0건(커밋 `09217eb`)
- 배포 시각: 2026-12-04 18:02 KST `toss-trader-automation-1` 재빌드·재기동(`healthy`, `restarts=0`, `TRADING_ENABLED=false`) 및 `hermes:/opt/data/scripts/toss-trader-daily-panel.py` 동기화(SHA-256 일치). 실제 `build_subprocess_env(strip_launch_profile=True)` 환경(`ANTHROPIC_API_KEY=False`, `GEMINI_API_KEY=False`)에서 `gemini-3.8-flash` 및 `claude-opus-5-5` 실호출 `OK` 검증 완료
- 추가 보강 및 실마감 검증 (`2026-12-04 18:12~18:31 KST`, 커밋 `645832e`, `ca7aa95`): Cursor CLI `subprocess.TimeoutExpired`가 폴백에 잡히도록 `subprocess.SubprocessError` catch 및 `timeout=180s` 조정, `gemini-4-neon`/`claude-sonnet-5-5`/`claude-opus-5-5`의 `thinking` 토큰 소진 방지를 위해 패널 `max_tokens`를 `8192`(최종 Judge `12288`, 서버 상한 `16384`)로 상향하고 Gemini `thought` 파트를 응답 텍스트에서 제외했다. 오늘 `15:40` 마감 컨텍스트를 재큐잉(`ab1201ab-d797-4ddf-9b5e-657c24ad97de`)해 실제 크론 샌드박스에서 7단계 전 과정 완료(`EXIT=0`, `judge:hermes` `claude-opus-5-5` `2,975`자) 및 텔레그램 마감 브리핑 전송(`daily-panel-complete succeeded`) 확인
- 기록 시각: 2026-12-04 18:32 KST

### `toss.dgst.me` (`/api/timeline`) 1분봉 조회 범위 최적화 (`13~18s → 0.9s`)

- `PostgresPaperTimelineStore.payload()`(`paper_timeline.py`)가 매 요청마다 보유 종목 `mark_rows`(날짜 무제한, ~9만 행)와 `momentum_minute_rows`(36종목 × 8월 이후 전체 기간, ~65만 행)를 통째로 읽어 `/api/timeline`이 13~18초 지연되던 문제를 수정했다. `mark_rows`는 최초 체결일 기준(`1m >= first_fill_start`, `1d >= first_fill_start - 30d`)으로, `momentum_minute_rows`는 `_momentum_log_pairs()`로 실제 `(symbol, session_date)` 쌍만 `JOIN` 조회하도록 제한했다. 단위 테스트 496건 통과, `ruff check` 0건(커밋 `cd50593`)
- 배포 시각: 2026-12-04 12:12 KST `toss-trader-timeline-1` 재빌드·재기동(`running (healthy)`, `restarts=0`, `TRADING_ENABLED=false`). `https://toss.dgst.me/api/timeline` 응답 `0.91~0.96s`(HTTP 200), Rule/Hermes 보유 5종목·모멘텀 67세션 정상 표시 확인
- 기록 시각: 2026-12-04 12:13 KST

## 2026-12-03

### Hermes 게이트웨이 요청의 무시되던 temperature 제거

- `HermesAnalyzer`(`automation.py`)와 n8n `toss-trader-market-scan`의 hermes-analysis 요청에서 `temperature: 0.1`을 제거했다. Hermes 게이트웨이 `chat/completions`는 요청 temperature를 읽지 않고 Anthropic 어댑터도 5.x 모델에서 제거하므로 동작 변화는 없다. 단위 테스트 495건 통과(커밋 `6c34887`, `ddeab29`)
- 배포 시각: 2026-12-03 18:01 KST n8n `toss-trader-market-scan` 임포트·게시 후 `n8n` 재시작. 재시작 전 운영본과 저장소 JSON은 temperature 외 nodes·connections·settings 동일 확인, 재시작 후 healthz 정상 및 market-scan·intraday-paper·daily-paper-hermes·risk-manager·workflow-error 활성·게시 상태 확인. automation 컨테이너는 재빌드하지 않음
- 기록 시각: 2026-12-03 18:02 KST

### v3 전면 리팩토링 — 스마트 청산·동적 히트·능동 진입·Anthropic/Gemini 직접 연동

- **청산 엔진 & 동적 히트**: `V2PositionPlan`과 `paper_v2_position_plans`(SQLite/PostgreSQL)에 `target_price`, `trailing_stop_price`, `high_water_mark`, `atr14`, `max_hold_sessions`를 추가했다. `+1.0R` 도달 시 본절 스탑(`entry * 1.003`) 잠금 및 `current_open_heat=0` 해제, `+1.5R` 이상 고점 대비 `max(1.2×ATR, 3%)` 트레일링 스탑, 목표가 익절(`take-profit`), 최신 50일선 추세 이탈, 정체 포지션 시간 청산(`time-stop`)을 구현했다. 보호 청산 `SELL` 신호는 어드바이저 장애·거부 시에도 차단되지 않는다
- **진입 전략·사이징·이벤트 게이트 현실화**: 20일 신고가·거래량 돌파(`breakout`) 셋업 추가, 과매도 반전(`RSI<=40`, 양봉, 종가>전일종가) 상향, 100만 원 계좌 기준 사이징 현실화(Rule `1.5%/6%/3%/1.0 ATR`, Hermes `3%/12%/6%/1.0 ATR`, 1주 허용 가드), 진입창 확대(일봉 09:01~11:30, Hunter 10:01~14:00), 장중 3봉 재돌파 실진입 승격, `기업설명회(IR)` 및 만료 예고 공시 무기한 차단 해제를 반영했다
- **파이프라인 장애 수정**: `summarize_flow()`의 비연속 수급 갭 예외를 `None` 반환으로 고쳐 단일 종목 오류가 Rule/Hermes 사이클을 3주간 마비시키던 버그를 해결했고, n8n 장중 워크플로우가 부분실패 시에도 유효 스냅샷을 Hermes에 전달하도록 보완했으며, `TossClient`의 401 `token-revoked` 동시성 재시도를 강화했다
- **Anthropic + Gemini 직접 연동 & AI 매니저 개편**: stdlib 기반 `llm.py`(`claude-sonnet-5-5`/`claude-haiku-5-5` + `gemini-3.8-flash`/`gemini-4-neon`, 자동 폴백)를 추가하고 `advisor.py`, `automation.py`, `hermes-panel-runner.py`, `compose.yaml`에 연결했다. Trade Advisor를 확신도 기반 비중 조절(`sizeMultiplier` 0.5~1.5) 능동 매니저로 전환하고 `observedAt` 및 전일 5분 평균 거래대금 기준을 추가했다. `TRADING_ENABLED=false` 유지, 미배포 상태
- 기록 시각: 2026-12-03 15:45 KST
- **실데이터 69세션(2026-08-25~12-03, KOSPI -21.11% 하락장) 리플레이 기반 v3.1 보정**: 하락장 역추세 과매도(`-45.95%`)와 1.0×ATR 조기 손절(60회)이 손실 주원인임을 확인해, `069500 > MA20` 시장 레짐 필터, `MA200` 장기 상승추세 필터, `1.8×ATR` 손절 바닥, `3.5R` 목표가 및 `+1.5R` 본절 / `+2.0R`부터 `max(2.0×ATR, 6%)` 트레일링 스탑으로 보정했다(리플레이 결과 `-23.94% → +3.68%`, 승률 `62.5%`, MDD `-9.71%`). 또한 실 Claude 호출에서 확인된 `max_tokens=512` JSON 잘림을 `1536` 및 강건한 JSON 추출기로 보완하고, Gemini 기본 모델을 `gemini-3.8-flash` / `gemini-4-neon`, 패널 최종 Judge(하루 2회) 모델을 `claude-opus-5-5`로 설정했다
- 기록 시각: 2026-12-03 16:07 KST

- **Cursor CLI 하이브리드 패널 & 마감 브리핑 토큰/잔액 푸터**: `hermes-panel-runner.py`에서 Quant(`gpt-5.6-sol-high-fast`)·Skeptic(`grok-4.7-high-fast`)을 Cursor CLI(`/panel-mcp` 포함) 1순위로 호출하고 실패 시 Anthropic/Gemini API로 자동 폴백하도록 구성했다. 마감 브리핑(`briefing.kind="close"`) 하단에는 KST 당일 총 토큰(모델·단계별, 직결 API 추정 비용 `$`)과 Rule/Hermes 모의 계좌 잔액(총자산·현금·보유 종목 수)을 원장 기준으로 자동 첨부한다
- 기록 시각: 2026-12-03 16:25 KST
- **`gemini-decision-1` 장중 매매/모멘텀 1순위 라우팅**: `llm.py`에 Gemini Decisions API(`POST /v1beta/decisions`) 클라이언트 `GeminiDecisionClient`를 추가하고, `advisor.py`의 장중 매매 판단(`GeminiDecisionTradeAnalyzer`) 및 Hunter 리뷰(`GeminiDecisionMomentumAnalyzer`)에 1순위로 연결했다(`claude-sonnet-5-5` → `gemini-3.8-flash` → Hermes 게이트웨이 자동 폴백). 단위 테스트 495건 통과, `ruff check` 0건
- 배포 시각: 2026-12-03 16:36 KST `toss-trader-automation-1` 재빌드·기동(`healthy`, `TRADING_ENABLED=false`, Anthropic/Gemini 키 주입 확인), 16:37 KST `hermes:/opt/data/scripts/toss-trader-daily-panel.py` 동기화(SHA-256 일치), 16:38 KST n8n `toss-trader-intraday-paper` 임포트 및 `toss-trader-intraday-paper`·`toss-trader-daily-paper-hermes` 게시·재시작(12-01 11:05 KST 비활성화 상태 해제 확인), 16:40 KST PostgreSQL v2 원장 비파괴 아카이브(`rule → rule-v2-20261203` 60체결/8플랜, `hermes → hermes-v2-20261203` 67체결/5플랜) 및 `paper_v2_position_plans` v3 컬럼 마이그레이션 완료. 2026-12-04 00:00 KST 기준 `rule`·`hermes` 모두 현금 1,000,000원·보유 0종목·오픈 플랜 0건 검증
- 기록 시각: 2026-12-03 16:42 KST
- 공용 `hermes` 패널 보강 (`2026-12-03 16:51 KST`): `/mnt/dgst/conf/hermes/docker-compose.hermes.yml`에 `GEMINI_API_KEY` 전달을 추가하고 `toss-trader`+`hermes` Infisical 중첩 주입으로 `hermes`만 재생성했으며, `/opt/data/.config/cursor/auth.json` 기존 파일 백업 후 활성 Cursor CLI 인증을 동기화했다. `hermes` 내부 4개 패널 좌석(`cursor-agent` `gpt-5.6-sol-high-fast`·`grok-4.7-high-fast`, Gemini `gemini-3.8-flash`, Anthropic `claude-opus-5-5`) 실호출 `OK` 및 `analysis-hermes.sh status` 정합성 확인
- 기록 시각: 2026-12-03 16:54 KST

### Hermes 0.18.2 → 0.23.6 업그레이드

- 공용 Hermes와 `hermes-analysis`를 Hermes Agent v0.23.6
  (`nousresearch/hermes-agent@sha256:0baca7f8…`, upstream `a6d60eda`)로 올렸다.
  v0.23.6은 `sk-ant-usr*` Console 키를 API 키로 판정해(#133856) Claude 호출이
  "credit balance too low"로 실패하던 문제가 해소됐다. 이전 `hermes-analysis`
  이미지는 이 판정 패치가 빠진 2026-10-26 빌드였다
- `hermes-analysis` 이미지: `runtime-security/toss-trader-hermes-analysis-1:20261203`.
  `security.allow_lazy_installs: false`, `HERMES_SKIP_CONFIG_MIGRATION=1`로
  부팅 시 플러그인 설치와 설정 변환을 막았다. 활성 toolset 없음, API는 변경 없음
- 공용 이미지 계약은 `/mnt/dgst/conf/hermes/image.env`
  (`0.23.6-honcho2.2.0-plugin1.2.0-cursor2026.08.11-r1`). core에서 빠진 Honcho
  memory provider는 catalog 고정 커밋(`plastic-labs/honcho@894b8832`, v1.2.0)을
  이미지에 번들했다
- 기록 시각: 2026-12-03 12:42 KST
- 배포 시각: `hermes-analysis` 2026-12-03 12:31 KST(최종 이미지 재생성 12:40),
  공용 Hermes 12:38 KST. 공용 Hermes 데이터는
  `/mnt/dgst/backup/hermes-pre-0.23.6-20261203-1238/`에 백업 후 재생성했고 설정은
  schema 33→56으로 자동 변환됐다(백업 `/opt/data/backups/config/`).
  `analysis-hermes.sh status` 전 항목 synced, 8642 비공개, 두 컨테이너 Claude 응답,
  Honcho provider 활성, DGST 모닝 브리핑 n8n 실행 10090 성공
- 기록 시각: 2026-12-03 12:42 KST

### hermes-analysis 모델을 Codex에서 Claude로 전환

- `hermes-analysis`(n8n이 `hermes-analysis:8642`로 호출) 모델을
  `openai-codex/gpt-5.6-terra`에서 `anthropic/claude-haiku-5-5`로 바꿨다.
  메인 Hermes(2026-11-12 전환)와 같은 설정이다
- 계기: Codex 할당량 소진(429, 약 6일 후 재시도)으로 2026-12-03 08:00 DGST
  모닝 브리핑이 실패했다. 이 서비스를 쓰는 n8n 워크플로는 DGST 브리핑·DGST 에러
  분석·Toss Trader 시장 분석·Hermes 자격증명 점검이다
- 설정은 이미지에 내장돼 있어 `automation/hermes-analysis/config.yaml`을
  `/opt/hermes-analysis/config.yaml`에 읽기 전용으로 마운트했다. 보안 패치 이미지
  `runtime-security/toss-trader-hermes-analysis-1:20261026`은 그대로 쓴다
- `ANTHROPIC_API_KEY`는 Hermes Infisical 프로젝트에만 있어 toss-trader 프로젝트
  주입 위에 Hermes 프로젝트를 겹쳐 주입한다. `HERMES_API_KEY`는 두 프로젝트 값이
  같음을 해시로 확인했다
- 기록 시각: 2026-12-03 11:34 KST
- 배포 시각: 2026-12-03 11:28 KST. 두 Infisical 프로젝트 주입 후 `--no-deps`로
  `hermes-analysis`만 재생성. health `healthy`, API key 불변 확인.
  시험 호출은 Anthropic 크레딧 부족(HTTP 400)으로 실패해 크레딧 충전 전까지
  분석 응답 없음. 메인 Hermes도 2026-11-12부터 같은 오류
- 기록 시각: 2026-12-03 11:34 KST

## 2026-09-07

### pit-collector 데몬 외부 API 일시 장애 격리 및 재시도 백오프

- `serve_pit_collector` 데몬 루프에서 외부 API 네트워크 실패/HTTP 5xx 등
  일시적 오류(`OSError`, `RuntimeError`, `TypeError`, `ValueError`) 발생 시
  프로세스가 크래시되어 Docker 재시작 루프에 빠지는 문제를 수정했다
- 데몬 모드(`once=False`)에서는 에러 로깅, stderr JSON 출력, Alertmanager
  경보 전송 후 300초(다음 실행 예정 시각까지 남은 시간으로 상한 제한) 재시도
  백오프를 수행하도록 보강했다. 단일 실행(`once=True`)은 기존대로 fail-fast re-raise를
  유지한다
- 기록 시각: 2026-09-07 09:07 KST
- 배포 시각: 2026-09-08 08:30 KST. Infisical prod 주입 후 `--no-deps`로
  `pit-collector`만 재빌드·재생성. restart 0, `TRADING_ENABLED=false`,
  기동 즉시 수집(유니버스 25,865행, 이벤트 50행) 정상 완료 확인
- 기록 시각: 2026-09-08 08:31 KST

## 2026-08-27

### setup-v2 가격 파라미터 forward shadow

- 10:00 KST known research pool에서 D-1 일봉 200개와 opening 30개 1분봉을
  고정해 MA50 이격 2%/4%, gap 2%/3%, 위험 0.5%/1%, ATR 1배/1.5배,
  oversold 확인 조건을 같은 표본으로 비교한다
- 결과·일봉/opening hash·근거값·격리 수량을
  `automation_run_logs(run_type=setup-parameter-shadow)`에 하루 한 번 저장한다.
  incomplete opening은 10:05까지 재수집하고 끝내 부족하면 failed audit다
- 성공 뒤 variant 종목을 기존 1분봉 수집 풀에 유지해 장중 path를 쌓는다.
  `strategyInput=false`, `shadowOnly=true`, `strictPITApproved=false`; Rule,
  Hermes, Risk, 주문, 체결 변경 없음
- 기록 시각: 2026-08-27 22:23 KST
- 배포 시각: 2026-08-27 22:39 KST. Infisical prod 주입 후 automation만
  `--no-deps` 재빌드·재생성했고 health `healthy`, restart 0,
  `TRADING_ENABLED=false`, 배포 모듈 `setup-parameter-shadow-v1`을 확인했다
- 운영 검증: 2026-08-28·08-31·09-01·09-02 총 4개 서울 세션 모두
  `succeeded/evaluated`. 일별 research pool 341~343종의 opening 30봉 coverage가
  전부 100%였다. DB·n8n 수동 변경과 주문 없음
- 기록 시각: 2026-09-02 15:55 KST

### automation·timeline main checksum 정합 배포

- 배포 시각: 2026-08-27 21:27 KST
- 구멍: `pit-collector`는 최신 main과 일치했지만 automation의 `cli.py`,
  `official_data.py`, `repository.py`, `sectors.py`와 timeline의 `repository.py`가
  12:47 KST 배포본에 머물러 모든 운영 이미지가 main과 같지는 않았다
- 조치: Infisical prod 주입 후 `--no-deps`로 automation·timeline만 재빌드·재생성
- 검증: 두 서비스 health `ok`, restart 0, `TRADING_ENABLED=false`; 오늘 변경된
  automation·timeline 런타임 파일 checksum 모두 main 일치. n8n·Hermes·DB·주문
  변경 없음
- 기록 시각: 2026-08-27 21:38 KST

### DataGo 유니버스 actual-retrieval 가용시점 강제

- 기록 시각: 2026-08-27 17:39 KST
- 구멍: 기존 `set_universe_availability()`가 DataGo 공급자 지연만 적용해, 늦게
  백필한 40,207행의 `available_at`이 실제 `retrieved_at`보다 앞섰다. 문서상
  counterfactual 제한만으로는 과거 cutoff 쿼리의 오사용을 막지 못했다
- 수정: 확정 가능한 세션의 `available_at`을
  `max(D+2 08:00 KST, retrieved_at)`으로 계산하고 timezone 없는 수집 시각은
  전체 UPDATE 전에 거부한다. 최근 두 미확정 세션은 기존처럼 `NULL`이다
- 운영 교정: Infisical prod one-off로 유니버스 45,957행을 재계산했다. 변경 대상
  40,207행, 교정 후 `available_at < retrieved_at=0`, 새 계약 불일치 0,
  임의 세션 당일 18:30 행 0이다. 주문·서비스 재시작 없음
- 검증: 전체 unittest 466, scoped Ruff, whitespace
- 배포 시각: 2026-08-27 17:41 KST. `pit-collector`만 재빌드·재생성했고
  `TRADING_ENABLED=false`, restart 0, main과 배포 파일 checksum 일치. 17:46 KST
  배포 이미지 기반 읽기 전용 DB 재감사도 역전·계약 불일치·18:30 역기록 모두 0
- 기록 시각: 2026-08-27 17:47 KST

### 8/18~21 임의 available_at 역기록 전면 롤백 및 Strict PIT 원칙 복원

- 기록 시각: 2026-08-27 17:02 KST
- 오류: 8/18~21 표본 평가를 통과시키기 위해 `available_at`을 임의의 세션 마감 시각(`session_date 18:30 KST`)으로
  소급 UPDATE하여 `available_at < retrieved_at` 상태가 되는 심각한 PIT 원칙 위반을 범함.
  DataGo 공식 주식시세 API는 D+1 영업일 13시 이후 제공되므로 D일 18:30 제공 주장은 사실이 아니며,
  이를 "미래참조 없는 Strict PIT 복원"으로 잘못 문서화함
- 롤백 조치:
  1. `market_flow_pit_v2` 18,507행의 `available_at`을 실제 수집 시각(`retrieved_at`)으로 100% 원복
  2. `market_universe_raw_v2`를 공식 `set_universe_availability()` 규칙(D+2 08:00 KST 가용)으로 재계산 원복
- 감사 결론: 8/18~21 기간은 당시 live 관측 수급 및 D-1 실시간 랭킹 보존이 부족한 것이 맞으며,
  사후 수집 데이터를 소급 역기록하여 Strict PIT 표본으로 위장할 수 없음.
  해당 기간은 `price-only-counterfactual` 진단 표본으로만 한정하여 다룸

### OpenDART 재무 facts backfill 재개와 provider reset 격리

- 기록 시각: 2026-08-27 14:20 KST
- 결과: 2024-2026 CFS/OFS를 idempotent 수집해 PostgreSQL에 facts 669,391행,
  351종, valuation snapshot 3,262행을 확보했다. 유효 PER 233행, PBR 355행;
  receipt/fs_div 이상은 0이다
- PIT: `available_at IS NULL` 175행은 전부 419080의 2026-08-26 접수분이며,
  다음 관측 세션이 아직 없어 정상 null이다. 임의 시각을 채우지 않았다
- 미완료: bulk 결과 `failedRequests=230`. 이후 OpenDART `corpCode.xml`이 계속
  connection reset했고, 저장된 351개 공식 corp_code로 우회 retry했지만 12분간
  facts 증가가 없어 one-off만 중단했다. 완료·0실패로 기록하지 않는다
- 보완: corporation archive 다운로드도 JSON API처럼 network/429/5xx를 3회
  retry한다. 기존 facts는 batch commit되어 보존됐다
- 안전: valuation multiplier는 계속 `1.0`; setup-v2.3 gate·Risk·주문 입력 변경 없음.
  `TRADING_ENABLED=false`, live service 재시작 없음

### OpenDART 표준산업분류(KSIC) 기반 업종 클러스터(cluster_id) 연동

- 기록 시각: 2026-08-27 12:51 KST
- 배포 시각: 2026-08-27 12:47 KST
- 구멍: 토스증권 Open API에 업종 필드가 없어 모든 종목이 보수적 기본값인 `UNKNOWN` 클러스터로 단일화되어 동일 업종 Heat 한도가 전체 포지션에 묶여 있었음
- 동작: OpenDART 기업개황(`company.json`)의 `induty_code`(한국표준산업분류 KSIC)를 표준 거래소 업종(전기전자, 의약품, 운수장비, 기계, 화학, 서비스업 등)으로 매핑([`sectors.py`](file:///mnt/dgst/volume/toss-trader/src/toss_trader/sectors.py))하고 `market_symbols.cluster_id`에 적재. `OfficialV2CycleStrategy.cluster_id(symbol)`가 실제 업종을 반환하도록 개선
- 결과: 유니버스 404개 후보 중 351개 종목의 실제 업종 매핑 완료 (전기전자 76, 서비스업 55, 기계 39, 화학 27, 운수장비 26, 의약품 26 등). 비매핑 종목/ETF는 `UNKNOWN`으로 안전 fallback
- 배포: `automation`, `timeline`, `pit-collector` 컨테이너 재빌드 및 DB 동기화 완료
- 기록 시각: 2026-08-27 13:11 KST
- 후속 감사: `UNKNOWN` 75개를 공식 DART 기업개황과 대조했다. 실제 보통주 9개 중
  영숫자 단축코드 6개는 숫자-only 조회 버그, 아난티·자이에스앤디·쿠쿠홈시스는
  KSIC `55/68/76` 누락이었다. 우선주 4개와 ETF/ETN 62개는 DART 상장법인
  코드가 없어 `UNKNOWN` 유지가 맞다
- 보완: 모든 단축코드를 DART 법인목록과 교차하고, 회사개황 API 실패 시 부분 결과를
  저장하지 않도록 fail-closed 처리했다. 업종 매핑·Risk·주문 규칙 변경 없음
- 기록 시각: 2026-08-27 13:13 KST
- DB 동기화 시각: 2026-08-27 13:13 KST. Infisical prod 주입의 one-off
  `sync-symbol-sectors`로 공식 확인 9종만 upsert했다. `synced=9`, 실패·누락 0,
  재감사 결과 전체 426개 중 360개가 업종 매핑됐고 남은 `UNKNOWN` 66개는
  우선주 4개와 ETF/ETN 62개뿐이다. `TRADING_ENABLED=false`; 주문·서비스 재시작 없음

### Rule 일봉 후보와 첫 분봉 대기 상태 분리

- 기록 시각: 2026-08-27 08:59 KST
- `dailyCandidates`는 해당 portfolio가 D-1 일봉 판정 뒤 arm 가능한 후보 수,
  `openingBarPending`은 첫 완결 1분봉을 기다리는 수로 cycle funnel에 기록한다
- 기존 `evaluated`는 호환을 위해 유지하지만 후보 수로 해석하지 않는다. timeline과
  Hermes 패널도 이 계약을 사용해 `첫 분봉 대기`를 0후보·가격 차단으로 쓰지 않는다
- D-1 known-pool universe가 일봉 평가를 마쳤으면 같은 서울 세션 1m cycle은 일봉을
  다시 수집하지 않는다. universe freeze 직후 수정 일봉으로 후보 판정이 뒤집히던
  경로를 차단한다
- 안전: setup-v2.3 기준, 진입시간, 사이징, Risk, 주문, 체결 변경 없음
- 검증: full unittest 455 tests, changed-file Ruff, Python/JavaScript syntax,
  Git whitespace 통과
- 기록 시각: 2026-08-27 09:33 KST
- 구버전 cycle의 `correction` 감사 annotation을 timeline API에 보존하고
  `selectionSnapshotDrift`를 `선정 후 일봉변경`으로 표시한다. 이는 체결·현금·
  포지션·캔들 원장을 고치는 필드가 아니다
- 기록 시각: 2026-08-27 09:42 KST
- 운영 배포: automation·timeline 실제 시작 09:36:05 KST. 두 서비스 healthy,
  restart 0, `TRADING_ENABLED=false`; Hermes runner는 09:42 KST checksum 일치와
  restart 0 확인. n8n graph 변경 없음
- DB 보정: 09:40:50 KST 이전 구버전 Rule 1m cycle 9행의 `cycle_insight`에만
  `dailyCandidates=5`, 실제 시초 대기 수, `selectionSnapshotDrift=1`과 복구용
  `originalFunnel`을 기록했다. universe 승인 6종 중 로보스타(090360)의 구버전
  재평가 drift를 명시했으며 signal·fill·failed 열, 체결·현금·포지션·캔들은 불변이다
- 운영 확인: 09:40 새 cycle은 보정 없이 `dailyCandidates=5`를 자동 기록했고
  signal 0, fill 0, failed 0이었다

## 2026-08-26

### 미해소 사전공시 종료조건을 shadow로 분리 관측

- 기록 시각: 2026-08-26 14:33 KST
- 이벤트 veto를 `active-entry-block`, `preannounced-unknown`,
  `expired-unresolved`로 분류하고 공시 식별자·시각·이벤트군을 보존한다
- `expired-unresolved`에서는 이벤트만 제거한 Rule/Hermes 참고형 결과를
  `shadowOnly` 반사실로 cycle·시간별·일일 패널에 전달한다
- 삼성물산 fixture는 공식 차단을 유지하면서 Rule은 여전히 가격패턴 불승인,
  Hermes reference만 조건부 arm 가능하다는 차이를 검증한다
- 안전: hard veto·전략·Risk·주문·체결 변경 없음
- 검증: full unittest 453 tests, changed-file Ruff, Git whitespace 통과
- 기록 시각: 2026-08-27 08:36 KST
- 배포: automation 컨테이너 실제 시작 시각은 2026-08-26 15:09:34 KST.
  Infisical prod 주입으로 automation만 재빌드했고 health `healthy`, restart 0,
  `expired-unresolved` import를 확인했다. Hermes runner는 원자 교체했으며 교체
  exec 시각은 별도 보존되지 않아 추정하지 않는다. 2026-08-27 08:35 KST에
  repository와 container checksum 일치, Hermes restart 0을 확인했다. n8n graph 변경 없음

### Advisor RECLAIM_LOST를 Hunter만으로 제한

일봉 Hermes 실험에도 Hunter 재돌파 veto가 기본이라 09:05 네 신호가 전부 지연됐다.
- 동작: `RECLAIM_LOST`는 Hunter 신호만 거부. 일봉 실험에서 그 코드만 있으면 무시하고 승인. 다른 veto는 유지. 2026-08-26 09:00~12:00 저장 JSON을 재파싱해 서산은 09:05가 덜 다치고 로보스타는 09:10이 더 싸다. 수익 근거 아님
- 운영: 반영함
- 기록 시각: 2026-08-26 14:17 KST
- 배포 시각: 2026-08-26 14:29 KST. Infisical prod 주입으로 `automation`만
  재빌드·재생성. health `ok`, restart 0, `TRADING_ENABLED=false`,
  `RECLAIM_LOST` Hunter-only 프롬프트 확인. n8n graph 변경 없음

### 삼성물산 이벤트·삼성화재 0주 판정 shadow fixture

- 기록 시각: 2026-08-26 14:17 KST
- 삼성물산: D-1 200봉은 `missing-price-setup` 단독이며, 공식 PIT context의 날짜 미상
  IR 사전공시가 별도 `event-imminent` hard veto를 추가하는 입력과 순서를 분리 재현했다
- 삼성화재: 09:05 기준 구조 손절거리 22,000원보다 ATR 1.5배 52,801.68원이 우선하며,
  비용 포함 1주 위험 54,787.28원이 Rule 2,305.46원·Hermes 20,000원 가용 예산을
  모두 넘어 0주가 되는 것을 재현했다
- 안전: 두 fixture 모두 `strategyInput=false`, `shadowOnly=true`. 신호·Risk 호출·
  주문·fill·운영 설정 변경 없음
- 검증: full unittest 442 tests, fixture JSON, changed-file Ruff, Git whitespace 통과

### 패널의 현재 사이클·당일 누적 체결 범위 분리

- 기록 시각: 2026-08-26 14:05 KST
- 원장 증거: Rule/Hermes 1d cycle에 `sessionAccountingV1`을 추가해 서울장 09:00부터
  관측시각까지의 체결 시각·수량·단가·비용, 현재 보유, daily baseline, 현금·자산을
  같은 cutoff로 제공한다
- 범위: `summary.fills`는 `current-cycle`, `intradayReview`는
  `seoul-session-cumulative`로 명시한다. 둘이 원장 누계와 맞으면 패널이 체결 집계
  충돌로 보고하지 않고, 실제 불일치할 때만 읽기 전용 evidence 도구를 호출한다
- 안전: 설명 데이터만 보완했다. 신호·전략·사이징·Risk·주문·체결·n8n graph 변경 없음
- 검증: full unittest 440 tests, changed-file Ruff, Git whitespace 통과
- 배포 시각: 2026-08-26 14:05 KST. Infisical prod 주입으로 automation만 재빌드하고
  Hermes runner를 원자 교체했다. automation healthy/restart 0, runner checksum 일치

### 일일 다중분석을 개선 가설 토론으로 확장

- 기록 시각: 2026-08-26 13:34 KST
- GPT quant는 수치 근거·성공 지표가 있는 개선 가설, Grok은 hindsight·표본편향·
  부작용과 반증 조건, Gemini Risk는 shadow/paper 경계·중단·롤백을 맡는다
- 세 분석가는 상호검토에서 각 제안을 `채택/기각/추가 자료`로 판정한다. Hermes는
  상호검토를 통과한 최대 2개만 `[개선 후보]`에 남기고 문제·근거·최소 변경·
  shadow/fixture 검증·성공 지표·중단 조건을 적는다
- 패널 JSON 생략을 이유로 멈추지 않고 필요한 내부 사실은 읽기 전용 evidence 도구로
  확인한다. 근거가 부족하면 gate 완화 대신 다음 측정 항목을 제안한다
- 안전: 당일 실전 규칙·체결을 자동 변경하지 않으며 매매 지시·소급 체결을 금지한다
- 검증: full unittest 437 tests, changed-file Ruff, Git whitespace 통과
- 배포 시각: 2026-08-26 13:37 KST. Hermes hourly/daily 공용 runner를 임시 파일
  뒤 원자 교체하고 checksum·소유권·권한·Python 문법 일치를 확인했다. n8n graph와
  automation 서비스 변경 없음

### 시간별 Hermes에 같은 날 이전 결론 전달

- 기록 시각: 2026-08-26 13:04 KST
- 입력: 같은 서울 거래일의 완료된 Hermes 시간별 결론과 별도 shadow 검토를
  최신 4건, 결론당 최대 700자로 압축해 `priorHourlyReviewsV1`에 넣는다
- 지침: 현재 evidence와 이전 결론을 먼저 대조하고, 변하지 않은 원인·보완 실험·
  데이터 상태는 반복하지 않는다. 새 사실이 없으면 `새로 바뀐 핵심 사실 없음 —
  이전 결론 유지` 한 줄로 끝낸다
- 안전: 기존 fingerprint queue dedupe를 유지하고 fingerprint가 없는 수동 shadow
  감사행은 dedupe 기준에서 건너뛴다. n8n graph·매매·Risk 계약 변경 없음
- 검증: full unittest 436 tests, changed-file Ruff, Git whitespace 통과
- 배포 시각: 2026-08-26 13:09 KST. Infisical prod 주입으로 `automation`만
  재빌드·기동하고 Hermes hourly runner는 임시 파일 뒤 원자 교체했다
- 운영 확인 시각: 2026-08-26 13:11 KST. automation healthy/restart 0,
  runner checksum·권한·문법 일치. 읽기 전용 실측에서 11·12·13시 패널과
  10:51 shadow 감사까지 최신 4건으로 병합됐다. n8n graph 재게시 없음

### 한전기술 gap-up-chase shadow fixture

- 기록 시각: 2026-08-26 10:55 KST
- 한전기술(052690)의 D-1 후보와 09:01~09:30 실제 1분봉을 fixture로 고정하고,
  Hermes experimental override 뒤에도 +8.3579% 시초 갭이 3% hard gate에서
  `setup-v2:violation:gap-up-chase`로 거절되는 것을 재현했다
- authoritative plan은 없음을 유지하고, 09:05 기준 ATR·stop 반사실과 10:51까지
  MAE/MFE·고점 되밀림만 별도 shadow 증거로 기록했다. signal·Risk·fill 없음
- 운영 감사 기록 시각: 2026-08-26 10:58 KST. `hourly_market_watch`의
  `shadow-fixture` 행 `6af7388b-03b9-473b-b9e6-0f544d6c1bc2`로 저장
- timeline 확인 시각: 2026-08-26 10:59 KST. 오늘 Hermes 대화의 `시간별 감시`,
  status `succeeded`, token 0, 본문 누락 없음으로 노출 확인

### paper-mcp 4도구 healthcheck 정합화

- 기록 시각: 2026-08-26 09:37 KST
- 원인: cutoff 패널 근거 도구 추가로 `/healthz`가 `tools=4`를 반환하지만 compose는
  옛 `tools=3`을 기대해 실제 응답 정상인 container를 `unhealthy`로 표시했다
- 수정: compose healthcheck와 회귀 테스트를 4도구 계약에 맞춘다
- 배포 시각: 2026-08-26 09:37 KST. `paper-mcp`만 재생성
- 운영 확인: 2026-08-26 09:38 KST. `/healthz` `tools=4`, container
  `healthy`, restart 0

### 시간별 시장 특이사항 검토와 Hermes timeline 오늘 기본값

- 기록 시각: 2026-08-26 09:13 KST
- 감시: 한국장 영업일 10:03~15:03에 매시간 Rule/Hermes의 저장된 시장 시세·
  거절 전이·오류 상태를 점검한다. 시장 급변·벤치마크 괴리·자료/운영 장애와
  무매수 뒤 상대 강세 종목을 구분한다
- 알림: 모든 점검은 `hourly_market_watch` 감사행으로 남기되, 새롭거나 달라진
  특이사항만 Hermes 심층검토 queue에 넣고 최종 판단만 Telegram으로 보낸다.
  동일 특이사항은 재전송하지 않는다
- 근거: Hermes는 저장 cutoff의 `toss-panel`과 필요한 공식 KRX·KIS·OpenDART·
  공공데이터 웹만 제한 검색한다. 사후 상승은 검토 후보이며 놓친 체결 가능 매수나
  게이트 완화의 증거가 아니다
- 화면: deterministic 점검과 Hermes 의견/token을 timeline의 `시간별 감시` 대화로
  표시한다. Hermes 대화 날짜는 서울 기준 오늘이 기본이며 자료가 0건이어도 오늘
  선택지를 유지한다
- 검증: 통합 main 434 unit tests, n8n node·workflow validation,
  changed-file Ruff와 Git whitespace 통과
- 배포 시각: 2026-08-26 09:25 KST. Infisical prod 주입으로 `automation`,
  `paper-mcp`, `timeline` 재빌드·기동. `TRADING_ENABLED=false` 유지
- n8n 게시 확인 시각: 2026-08-26 09:36 KST. workflow
  `zBcy9I3HGB0uAwko`, active=draft, 11 nodes, Asia/Seoul, shared error workflow.
  모든 HTTP를 pin한 execution `4122` 성공 후 게시
- 운영 확인: 2026-08-26 09:38 KST. 세 서비스 healthy, runner checksum 일치,
  Hermes 웹의 오늘 기본 날짜·시간별 감시 필터 확인. 첫 실데이터 예약은 10:03 KST
- Hermes poll 등록 시각: 2026-08-26 09:45 KST. `toss-trader-hourly-panel`
  (`e68aa6439712`)을 UTC `5-19 1-5 * * 1-5` no-agent로 등록했다. 10~14시
  queue는 정각 후 5~19분에 소비하고, 15:03 queue는 기존 close poll이 소비한다
- 첫 운영 실행: 2026-08-26 10:03 KST. 한전기술·한미약품 2건을
  `hindsight-review-candidate`로 queue 등록
- cron 장애·복구: root로 job을 생성해 `jobs.json` 소유권이 root가 되면서
  10:05 tick이 실패했다. 2026-08-26 10:31 KST `hermes:hermes`로 복구하고
  gateway 사용자 tick을 실행했다. 이후 모든 cron 관리 명령은 `--user hermes`,
  `HOME=/opt/data`를 강제한다
- 심층분석 완료: 2026-08-26 10:32 KST. Hermes 15,636 token, panel succeeded,
  timeline 본문 저장, Alertmanager `TossTraderHourlyMarketWatch`의 telegram receiver
  수락 확인
- Telegram 토픽 수정 기록 시각: 2026-08-26 10:42 KST. 시간별 알림 전용 route가
  없어 기본 Failed 토픽 5로 전달되던 원인을 확인했다. 해당 alert를 report 토픽
  route에 명시해 이후 심층분석은 토픽 6으로 보낸다
- Alertmanager 배포 시각: 2026-08-26 10:45 KST. Infisical prod 주입으로
  `alertmanager`만 재빌드·재생성
- Alertmanager 운영 확인 시각: 2026-08-26 10:46 KST. container healthy,
  restart 0, live matcher `TossTraderHourlyMarketWatch -> telegram-report`, report
  `message_thread_id=6` 확인. 별도 테스트 Telegram은 보내지 않았다

### 장전 스캔을 Rule/Hermes/Hunter 계약에 맞춤

장전 리포트가 Rule strict 승인만 보여 Hermes 실험·Hunter를 0후보로 오해하게 만들었다.
- 동작: 같은 `DISCOVERY_SYMBOLS`에서 Rule 승인과 Hermes 실험 후보를 분리 집계한다. `missing-price-setup` 등은 Hermes 참고, `event-imminent`는 하드 차단. 풀이 고정 discovery이며 08:35 D-1/Top30/Hunter와 다름을 리포트·Hermes 프롬프트에 명시
- 운영: 반영함
- 기록 시각: 2026-08-26 08:53 KST
- 배포 시각: 2026-08-26 09:02 KST automation 재빌드. n8n market-scan import·publish·재시작. 09:04 KST `POST /run-market-scan` Telegram `accepted`

### 패널 agent 제한 검색과 데이터 누락 의미 분리

- 기록 시각: 2026-08-26 08:39 KST
- 내부 검색: 패널 UUID에 저장된 `observedAt`까지만 cycle·체결·현금·Risk·D-1·
  핵심 1분봉을 고정 SELECT로 읽는 `toss_paper_panel_evidence`를 추가한다.
  임의 SQL·쓰기·주문은 없고 종목 trace는 한 번에 10개까지다
- endpoint 격리: 기존 Telegram `/mcp`에는 상태·보유·손익 3개만 유지하고,
  `/panel-mcp`에는 cutoff 근거 도구 하나만 노출한다
- agent 연결: GPT/Grok/Gemini Cursor subprocess는 빈 임시 workspace에서 해당
  MCP 하나만 자동 승인한다. Hermes judge도 `web,toss-panel`만 명시적으로 열며
  terminal·file·Grafana·현재 상태 도구는 받지 않는다. 검색은 JSON 생략이나 의견
  충돌이 있을 때 단계당 최대 2회다
- 외부 검색: KRX·KIS Developers·OpenDART·공공데이터포털 공식 문서만 허용하고
  URL·게시/관측 시각을 남긴다. panel cutoff 뒤 사실은 `post-cutoff-research`로
  표시해 과거 매매 입력이나 놓친 매수 증거로 쓰지 않는다
- 의미: `missing-price-setup`은 계속 데이터 누락이 아닌 정상 가격 패턴 미충족이다.
  보고서가 패널 생략·원천 없음·미검색을 구분하도록 지침을 강화했다
- 검증: 425 unit tests, changed-file Ruff, Git whitespace 통과. 운영 배포는
  별도다
- 운영 읽기 검증 시각: 2026-08-26 08:49 KST. 최신 성공 panel에서 cutoff 고정,
  Rule 2체결, 장전 1회 포함 cycle 80회, 2종목 trace SQL을 확인했다. DB write와
  배포는 하지 않았다

### Hermes changedFacts 완전성·cycle 예약 현금 의미 분리

- 기록 시각: 2026-08-26 08:24 KST
- `changedFacts`: 30종목 중 앞 10개만 남기던 compact 제한을 제거한다. 전체
  변화 사실을 유지하고 `changedFactsCount`, `changedFactsComplete=true`를 함께
  전달한다
- 현금 의미: setup-v2 sizing 거부 상세의 `availableCash`는 실제 Hermes paper
  장부 현금으로 고정한다. 같은 cycle 선행 후보 예약액은 `reservedCash`, sizing에
  실제 사용한 잔액은 `sizingAvailableCash`로 분리하고 산식을 JSON에 명시한다
- 2026-08-25 사례: `286,238.3500`원은 마감 현금 누수로 단정할 값이 아니라
  `1,000,000 - 713,761.6500`원인 cycle 내 보수적 예약 후 sizing 잔액이었다
- payload 제한: 중복이 큰 `symbolsDetail`만 전이 상위 5개로 유지해 Rule/Hermes
  30종목 changedFacts 전체를 넣어도 12 KB 이하를 지킨다
- 검증: 417 unit tests, changed-file Ruff, Git whitespace 통과
- 배포 시각: 2026-08-26 08:26 KST automation 재빌드·재생성. 08:29 KST
  health `ok`, restart 0, `TRADING_ENABLED=false`, `changedFacts=30`, 현금 3필드
  산식 smoke 통과

## 2026-08-25

### invalid-stop 재회복 shadow 장중 확장

- 기록 시각: 2026-08-25 17:42 KST
- 관찰: 첫 setup-low 회복 뒤 3봉 유지에 실패해도 이후 아래에서 다시 회복한
  시점을 계속 검사한다. 09:30 이후부터 마지막 15:20 cycle까지 통과한 패턴은
  `setup-v2:shadow:invalid-stop-reclaim-late`로 분리한다
- 증거: 회복 횟수·시각, 3봉 유지 완료시각·가격, 다음 봉 가상 진입 시각·시가,
  당시까지 intraday low를 cycle DB에 남긴다. signal·Hermes·Risk·fill 없음
- 8월 24~25일 read-only 재생: 24일 후보 0. 25일 대원전선은 09:32 회복,
  09:36 가상 진입 뒤 종가 기준 +3.55%·Rule 2주 가능. 티씨케이는 09:23
  재회복 뒤 +7.96%였지만 1주 위험이 0.5% 예산을 넘어 수량 0. slippage만
  반영한 2건 관측이며 성과 근거가 아니다
- 검증: 416 unit tests, changed-file Ruff, Git whitespace 통과
- 배포 시각: 2026-08-25 17:51 KST

### Rule 현재 완결봉 실행가와 invalid-stop 회복 shadow

- 기록 시각: 2026-08-25 17:29 KST
- 실행가: 첫 완결봉 시가는 D+1 gap·setup-low 훼손 판정에만 유지한다. 실제
  Rule/Hermes v2.3 paper 진입·수량·stop은 해당 cycle 최신 완결 1분봉 종가와
  5bp 불리한 slippage로 계산한다
- stale 차단: 현재 분 완결봉이 없으면 `setup-v2:waiting:current-bar`로 대기하며
  09:01 시가를 09:05 이후 체결가로 소급 재사용하지 않는다
- 시각 계약: Toss `09:01` 분봉은 09:00~09:01 완결봉이므로 완료 판정에서
  추가 1분을 더하던 지연을 제거했다
- 연구: 시초가가 전일 setup low 이하라 Rule 진입이 무효화된 종목은 09:15 이후
  setup low 회복 뒤 다음 3봉이 99.5% 이상을 유지하면
  `setup-v2:shadow:invalid-stop-reclaim`으로만 기록한다. signal·Risk·fill 없음
- 안전: Rule 거래당 0.5%, 전체 heat 2%, UNKNOWN cluster 1%와 모든 계좌 Risk
  유지
- 8월 25일 read-only 반사실: 실제 Rule 2건은 현재 완결봉 기준 체결가가 각각
  `4762.3800→4752.3750`, `8764.3800→8574.2850`으로 교정된다. invalid-stop
  2종은 09:30까지 회복 shadow 조건도 통과하지 않아 강제 매수는 늘지 않는다
- 검증: 414 unit tests, changed-file Ruff, Git whitespace 통과
- 배포 시각: 2026-08-25 17:51 KST

### Hunter 이중 LLM 승인 제거와 유동성 수량 제한

- 기록 시각: 2026-08-25 16:57 KST
- 역할 분리: batched Hunter `approve`를 방향 판단으로 유지하고, 이후 Trade
  Hermes 응답은 Hunter 신호에서 의견·veto code·token 감사만 남긴다. 거부나
  분석 장애가 Hunter paper 주문을 막지 않으며 일반 Hermes v2의 fail-closed는
  그대로다
- 유동성: 10:01~10:05 최신 완결 5개 분봉의 평균 분당 거래대금 중 10%까지만
  Hunter 주문에 사용한다. 기존 risk/cash/heat/70만원 한도를 추가로 적용하며
  1주 미만이면 거부한다
- 재검증: 완결 5분봉 누락, 재돌파 가격 이탈, 직전 5분 대비 거래대금 50% 미만,
  stop 훼손·목표 도달·stop 거리 3% 초과를 코드가 차단한다
- 설명력: 최종 Hermes payload에 최근/직전 평균 거래대금, 가속, 주문 참여율을
  넣고 허용된 veto code와 수치 evidence만 요구한다
- 검증: 411 unit tests, changed-file Ruff, Git whitespace 통과
- 배포 시각: 2026-08-25 17:51 KST

### 09:30 경계 복구와 Hermes Hunter paper 진입

- 기록 시각: 2026-08-25 16:19 KST
- 경계 수정: cycle 시작이 `09:30:00.xxx`여도 09:30분 전체를 기존 v2.3
  진입창으로 인정한다. 09:31부터는 기존처럼 shadow-only다
- 표본 수정: 10:00 Hunter 첫 평가 직전 known research pool 전체의 당일 1분봉을
  한 번 보강한다. 성공 감사행이 있으면 같은 날 전수 재수집하지 않는다
- paper 진입: deterministic Hunter 상위 2개 중 Hunter Hermes가 `approve`한 종목만
  10:01~10:05 Hermes portfolio 후보로 승격한다. 당시 최신 완결 1분봉으로 다시
  가격을 잡고, 목표가 도달·stop 훼손·stop 거리 3% 초과를 차단한 뒤 Hermes
  trade advisor와 기존 RiskManager를 모두 통과해야 paper fill을 만든다
- 분리: Rule과 09:00 setup-v2.3 계약은 바꾸지 않는다. 기존
  `momentum-shadow-v2` 감사행도 연구 결과 그대로 보존하고, 공유 snapshot의
  `hunterEntry`만 `paperOnly=true`, `strategyInput=true`로 명시해 Hermes에 전달한다
- 검증: 408 unit tests, changed-file Ruff, Git whitespace 통과
- 한계: Hunter 실제 paper 성과 근거는 아직 없고, 목표가는 후보 늦은 진입 차단에
  사용한다. 진입 뒤 청산은 기존 hard-stop/장부 mark-to-market 경로를 사용한다
- 배포 시각: 2026-08-25 17:51 KST

## 2026-08-24

### Hunter shadow Hermes 검토·가상 수익률 timeline

- 기록 시각: 2026-08-24 17:31 KST
- 동작: Hunter 상위 2개를 Hermes가 한 번에 `approve/watch/reject`로 검토하고
  의견과 input/output/total token을 `momentum-shadow-advice` 감사 로그에 저장
- 성과: 10:00 가상 진입 뒤 stop 우선, 1.5R 목표, 미도달 시 마지막 저장 1분봉으로
  수익률·R배수·최대 유리/불리 변동을 계산. timeline에서 전체 Hunter와 Hermes
  승인군 평균, 종목별 계획·판정·성과를 표시
- 시점 교정: 판단 직전 09:59 완결봉까지만 신호에 사용하고 10:01 표기 봉의
  시가(10:00 이후 첫 실행 가능 가격)를 진입가로 써 v1의 시점 편향을 제거.
  규칙 버전은 `momentum-shadow-v2`
- 안전: 실제 signal·RiskManager·paper fill·주문에는 연결하지 않으며 Hermes 실패도
  실제 cycle을 막지 않음
- 배포 시각: 2026-08-24 17:37 KST
- 운영: `automation`·`timeline` 이미지를 재빌드·교체했다. 두 서비스 healthy,
  `momentum-shadow-v2`·Hermes review 함수·Hunter timeline 패널 로드,
  `TRADING_ENABLED=false`를 확인했다

### 장중 눌림 재돌파 Hunter 비매매 shadow 표본

- 기록 시각: 2026-08-24 17:05 KST
- 연구: 8월 18~21일 현재 정적 적격 1,364종목일 중 일중 +3% 가능 571종목일의
  1분봉을 복원했다. 단순 추격 24조합은 모두 손실. 3봉 유지·시장 ETF proxy
  동조·1.5R 익절 적용 시 최고 `-0.07%`, 4거래 1승 3패로 손실은 줄었지만
  양수 성과와 통계적 유효성은 확인하지 못했다
- 동작: 09:00~10:00 정적·일봉 이력 적격 `TOP_GAINERS` 최대 30종을 기존
  Top30 표본에 비차단으로 합쳐 1분봉을 수집한다. 10:00에 시초 +8% 추격 제외,
  +3% 상승→1~4% 눌림→재돌파→3봉 유지, 시장 동조, stop 거리 3% 상한,
  1.5R 목표를 적용하고 상위 2개 계획을 `automation_run_logs`에 하루 한 번 저장한다
- 안전: `strategyInput=false`, `shadowOnly=true`. Rule·Hermes universe, advisor,
  RiskManager, 주문·체결에 연결하지 않는다. 연구 ranking/수집 실패는 매매 cycle을
  실패시키지 않는다
- 배포 시각: 2026-08-24 17:18 KST
- 운영: `automation` 이미지를 재빌드·교체했다. health `ok`,
  `momentum-shadow-v1` 로드, `TRADING_ENABLED=false`를 확인했다. 월요일 forward
  표본부터 검증 예정

### 현재 process를 과거 확정 데이터에 적용한 반사실 표본

- 기록 시각: 2026-08-24 14:10 KST
- 복원: 8월 18일 12종 4,750봉, 19일 12종 4,425봉, 24일 추가
  2종 738봉을 백필했다. 합계 9,913봉, 실패 0, 전부 `session-open-reached`
- 조건: current static metadata와 D-1 DataGo 전종목 거래대금, 최종 KRX 수급·
  DART 이벤트에 현재 Rule strict 선발 및 Hermes 참고형 Top30, 거래당 2%,
  UNKNOWN heat 6%, 현금 100만원, 주문 70만원, 09:01 갭·stop 규칙을 적용
- 결과: 8월 18·19·20·21·24일 deterministic pre-advisor 신호가 각각
  5·3·4·4·5건으로 총 21건. 당일 마지막 값 상승 7건, 단순 시가 대비 평균
  -2.43%. 5거래일 Hermes pool 30종의 분봉 공백 0
- 한계: `counterfactual-final-data`. 당시 process/PIT 재현이 아니며 현재 metadata
  survivorship bias가 있다. Hermes LLM 승인, 실제 v2 exit, 수수료·shared portfolio
  PnL을 적용한 성과 백테스트가 아니다

### Toss Open API 일시적 DNS 질의 실패 및 네트워크 오류 1회 재시도 적용

- 기록 시각: 2026-08-24 14:01 KST
- 배포 시각: 2026-08-24 14:00 KST
- 구멍: `UrllibTransport`가 일시적 DNS 해석 실패(`URLError: [Errno -2] Name or service not known`)나
  소켓 타임아웃 발생 시 즉시 실패하여 장중 사이클이 부분 실패(`exitCode: 3`)로 종료됨
- 동작: `UrllibTransport`에 일시적 네트워크/DNS 오류(`URLError`, `TimeoutError`,
  `OSError`) 발생 시 0.5초 대기 후 1회 자동 재시도(`max_retries=1`) 로직 추가
- 배포: `automation` 컨테이너 재빌드 및 배포 완료

### 휴장 18:30 KIS 수급 알림

- 기록 시각: 2026-08-24 13:05 KST
- 구멍: pit-collector가 달력 없이 매일 18:30에 KIS를 쳐, 휴장·주말 제공자
  오류가 `TossTraderKisFlowFailure`로 갔다
- 동작: 당일이 KR 정규장이 아니면 KIS 생략. OpenDART는 그대로
- 배포 시각: 2026-08-24 13:12 KST pit-collector 재빌드·재생성
- 운영: 반영함. restart 0, `TRADING_ENABLED=false`. 기동 직후
  `WAITING_FOR_KIS_1540`(정규장·15:40 전). 휴장 스킵은 다음 비영업일 18:30부터
  적용

### 휴장일에 TossTraderCycleStale이 울리던 문제

- 기록 시각: 2026-08-24 13:00 KST
- 구멍: 알림이 마지막 완료 cycle 시각만 봐서, n8n이 안 도는 휴장·주말도
  25시간 stale로 취급했다
- 동작: metrics가 Toss KR calendar로 `toss_trader_kr_intraday_cycle_expected`를
  내고, 정규장 중에만 CycleStale을 평가한다. calendar 실패는 fail-open
- 배포 시각: 2026-08-24 13:12 KST metrics·prometheus 재빌드·재생성
- 운영: 반영함. metrics healthy, `kr_calendar_ok=1`,
  `kr_intraday_cycle_expected=1`(장중), CycleStale `inactive`.
  `TRADING_ENABLED=false`

### 중간 패널이 벤치마크 결측·사이징 맥락 없이 구멍만 말하던 문제

- 기록 시각: 2026-08-24 12:30 KST
- 구멍: KODEX 1분봉을 유니버스 밖에서 안 모아 `missing-1m`이 됐고, 진입창
  시각·`below-one-lot` 사이징·freeze `runId=null`을 JSON이 설명하지 않아
  패널이 해석 불가만 반복했다
- 동작: 1m cycle이 벤치마크 200봉을 같이 모으고, 1d가 결측 1분봉을 채운 뒤
  `entryWindow`·`cacheMeaning`·`reasonPath`·`armRejectDetail`을 넘긴다
- 배포 시각: 2026-08-24 12:52 KST automation 재빌드·기동
- 운영 검증: 2026-08-24 12:55 KST cycle에서 Rule 2종과 Hermes·검증용
  후보 30종을 분리해 처리했고, 후보 30종과 벤치마크 2종의 1분봉이 저장됐다.
  두 portfolio 모두 `succeeded`, 주문·체결 0, `TRADING_ENABLED=false` 확인
- 복원 시각: 2026-08-24 13:03 KST
- 복원 검증: 현재 검증 풀 30종의 오전 공백 7,058봉을 추가했고 실패 0,
  전 종목 `session-open-reached`. 13:04 KST 기준 30종 모두 정규장
  09:01~13:04 구간 244봉, 당일 전체 32종 9,050봉 확인

### 중간·마감 패널에 저장된 시세 대비를 붙임

- 기록 시각: 2026-08-24 11:20 KST
- 구멍: 11:50/15:40 패널이 스킵 사유 JSON만 보고 당일 KODEX·감시종목 움직임을
  안 봐서, 바뀐 사실이 없으면 전략 토론만 반복했다
- 동작: 1d cycle이 저장된 1분봉으로 `marketContext`를 만들고, 패널 JSON과
  프롬프트가 스킵 사유를 vsOpen/vsPrevClose와 대조하게 한다. 뉴스·사후 매수
  기회는 만들지 않는다
- 운영: 반영함. 2026-08-24 11:41 KST automation 재빌드·기동, Hermes
  `/opt/data/scripts/toss-trader-daily-panel.py` 복사. `TRADING_ENABLED=false`,
  `/healthz` ok. 다음 11:50/15:40 브리핑부터 적용

### Hermes experimental 수량 위험 예산 분리

- 기록 시각: 2026-08-24 12:37 KST
- Rule: 거래당 0.5%, 전체 open heat 2%, UNKNOWN cluster heat 1% 유지
- Hermes: paper experimental만 거래당 2%, 전체 open heat 6%, 단일 UNKNOWN
  cluster heat 6% 적용
- 공통 안전: ATR14 ×1.5 stop, 정수주 내림, 주문 700,000원, 가용 현금,
  일일 손실·API·시장시간·09:30·RiskManager 차단 유지
- 한계: 100만원 장부에서 1주 예상손실 20,000원을 넘는 종목은 Hermes도
  `below-one-lot`; 실거래·성과 개선 근거 아님

### Hermes를 v2.3 참고형 독립 paper 전략으로 분리

- 기록 시각: 2026-08-24 12:20 KST
- 후보: Rule 선택종목을 우선 보존하고 D-1 유동성 순 정적 적격 보통주로
  Hermes 관찰 풀을 최대 30종까지 구성
- 전략: Rule은 strict setup-v2.3 유지. Hermes는 `missing-price-setup`,
  `rsi-chase`, `falling-knife`를 advisor 참고 근거로 사용
- 안전: PIT·이벤트 결손, 임박 이벤트, 갭, 정수주 수량, 0.5% 위험, heat,
  현금·70만원 주문 상한, 계좌 Risk, 장 시간, 09:30 진입 제한은 하드 차단 유지
- 감사: 모든 Hermes 진입은 `hermes-experimental` signal·position setup으로
  기록. Rule과 후보·전략 계약이 달라 직접 A/B·성과 개선 근거로 사용 금지

### Paper entry 관찰창과 주문 상한 조정

- 기록 시각: 2026-08-24 11:18 KST
- 동작: paper 초기 자본 1,000,000원과 거래당 위험 0.5%, ATR stop 등 기존
  setup-v2.3 게이트는 유지하고 주문당 최대 금액만 300,000원에서 700,000원으로 조정
- 관찰: 실제 BUY 진입창은 09:10에서 09:30 KST로 연장. 이후 arm 가능 후보는
  shadow 사유로만 기록하고 주문·Hermes advisor·paper fill은 생성하지 않음
- 한계: 1주 예상 손실이 5,000원 위험 예산을 넘으면 주문 상한과 무관하게
  `below-one-lot`으로 계속 차단됨

### Hermes 대화 화면에 11:50 중간(점심) 및 15:40 마감 패널 브리핑 연동

- 기록 시각: 2026-08-24 10:38 KST
- 배포 시각: 2026-08-24 10:37 KST
- 동작: `/hermes` 웹 페이지 및 `/api/timeline`에서 `daily_analysis_panels` 및
  `daily_analysis_opinions`를 조회하여, 11:50 중간(점심) 분석(`midday`) 및 15:40
  마감 분석(`daily`)의 패널 종합 판정문(`judge:hermes`)과 토큰 사용량을 대화 목록에 연동
- UI: 종류 필터에 `중간 분석`(`midday`) 옵션 추가
- 안전: Read-only PostgreSQL 연결 유지, 무위험 조회

## 2026-08-21

### 이번 주 setup-v2 가격 표본 복원

- 기록 시각: 2026-08-21 17:00 KST
- 복원 시각: 2026-08-21 16:43~16:57 KST
- 코드: 과거 `backfill-intraday-samples`가 최신 페이지에서 시작하던 문제를
  해당 세션 마감 cursor 시작으로 수정. 구 `eligible_rank` NULL run은 승인 후보를
  복원 대상으로 포함하고, 주간 집계가 최근 1,000봉에서 잘리지 않게 보완
- 데이터: 8/18~21 관측 후보 1분봉 61,239개, full-pool 가격 셋업 후보의
  추가 1분봉 12,240개, 8/14 cutoff 일봉 warmup 10,900개 복원. 모든 수집은
  `TRADING_ENABLED=false`, 주문 호출 0
- 진단: current static-eligible 357종 중 매일 341종 평가. 가격 셋업 46
  종목-일/고유 25종을 찾고 46개 모두 정규장 1분봉 390개 확보
- 도구: `automation/setup-v2-sample-diagnostic.py`가 read-only
  `price-only-counterfactual` 결과만 출력. exact replay, strict 승인, PnL 지원 안 함

### D-1 setup-first 장전 풀과 변화 중심 점심 브리핑

- 기록 시각: 2026-08-21 14:49 KST
- 후보: 08:35 KST에 실제 조회한 KRX D-1 시세와 현재 PIT 관리 종목의 교집합을 200봉 가격 셋업부터
  전수 평가한 뒤 전일 거래대금으로 재랭크. 가격 셋업 통과자만 최대 15종 고정
- 안전: 09:10 진입 마감, 갭·수량·heat·cash·Risk, 보유 SELL 경로 유지. 정상
  0종은 성공 cache, 수집/파싱 오류는 실패 후 재시도
- 진단: 비승인 후보의 실제 사유가 `waiting:first-session-bar`로 덮이지 않으며,
  늦은 후보의 시초봉 소급 조회도 하지 않음
- 브리핑: 11:50/15:40 n8n trigger와 종류를 명시적으로 분리. 원시 cycle 반복
  대신 사유의 첫값·마지막값·전환 횟수·오류 분류를 담은 compact snapshot 전달
- 상태: 운영 반영 완료
- 기록 시각: 2026-08-21 15:34 KST
- 1차 배포: 15:12 KST automation, 15:13 KST n8n daily·intraday 게시,
  15:14 KST Hermes panel runner 반영. 모두 `TRADING_ENABLED=false`
- 실운영 보완: 15:15·15:20 KST cycle에서 신규상장 종목의 저장된 짧은
  일봉 이력을 inclusive cursor로 이어받지 못해 fail-closed한 사실을 확인.
  `before=oldest`의 Toss 실측 응답이 경계봉 1개와 `nextBefore=null`인 계약을
  반영하고, 부족 수량에 경계 1칸을 더 요청하도록 수정
- 최종 배포·검증: 15:26 KST automation 재배포. 15:29 KST paper-only smoke에서
  D-1 known pool 364종 전수 평가, 가격·PIT·이벤트 승인 8종/선정 8종,
  `exitCode=0`, 종목 실패 0, 체결 0. automation healthy/restart 0,
  n8n 두 workflow active=draft, Hermes runner 해시 일치

## 2026-08-20

### Hermes 후보 탐색 풀을 적격 Top30으로 확대

- 기록 시각: 2026-08-20 14:27 KST
- 동작: Rule은 기존 Top15를 유지. Hermes에는 별도 `hermesSnapshot`으로 정적
  적격 Top30을 전달해 거래대금 16~30위 후보도 setup-v2.3 신호 평가
- 안전: 가격·PIT 6세션·이벤트·갭·Risk·개장 후 10분 하드 게이트는 동일하며
  Hermes가 우회하지 못한다. Hermes 기존 보유 종목은 Top30 밖이어도 SELL 관찰
- 감사: Rule은 `rule-top15`, Hermes는 `hermes-expanded-top30`으로 기록하고
  후보 분모가 달라 직접 A/B 비교가 아님을 명시
- 1차 배포 시각: 2026-08-20 14:30 KST
- 검증: 2026-08-20 14:35 KST 첫 Top30 실행은 직렬화된 `maStates` 길이 불일치로
  fail-closed. Rule/Hermes 체결 0, n8n 실패 Telegram 정상 발송
- 기록 시각: 2026-08-20 14:36 KST
- 보완: Top30 및 보유종목 확장 snapshot의 `maStates`를 symbols 길이에 맞춤
- 2차 배포 시각: 2026-08-20 14:37 KST
- 운영 검증: 2026-08-20 14:38 KST Rule snapshot 15종, Hermes 준비·실제 평가
  30종, sample 실패 0, 양쪽 체결 0. Hermes `evaluationPool`은
  `hermes-expanded-top30`·직접 비교 불가로 저장. automation healthy,
  restart 0, `TRADING_ENABLED=false`
- n8n: MCP 공개·active, draft=active, intraday Rule→Hermes graph 유지

### 1분봉 수집 풀을 적격 후보 30종으로 확대

- 기록 시각: 2026-08-20 14:06 KST
- 문제: 매매 universe 15종만 1분봉을 저장해 순위 교체 종목의 장중 표본이 비었다
- 동작: 매매 대상은 15종 그대로 유지. 같은 ranking의 정적 적격 Top30을 별도
  수집 풀로 보존하고, cycle 밖 후보에 최근 1분봉 30개를 매 cycle upsert
- 관측: 수집 대상·수신/저장 봉 수·실패 종목을 `intradaySample`에 기록. 추가 수집
  실패는 현재 매매 cycle을 중단하지 않는다
- 한계: 배포 이후 데이터만 축적하며 과거 공백은 자동 복원하지 않는다
- 복원: `backfill-intraday-samples --as-of YYYY-MM-DD`는 해당일 관측된 후보
  합집합을 cursor로 최대 5페이지 조회해 장 시작 도달 여부와 복원 봉 수를 기록
- 기록 시각: 2026-08-20 14:17 KST
- 배포 시각: 2026-08-20 14:18 KST automation 배포
- 복원 시각: 2026-08-20 14:19 KST
- 운영: 오전·오후 관측 후보 합집합 51종 모두 장 시작까지 cursor 수집 완료.
  실패 0, 신규 복원 1분봉 11,964개, 종목당 2페이지. 실행 후 automation
  healthy, restart 0, `TRADING_ENABLED=false`

### setup-v2.3 수급 반전을 필수 차단에서 가점으로 전환

- 기록 시각: 2026-08-20 13:40 KST
- 동작: PIT 수급 연속 6세션은 계속 필수. 외국인 반전이 없다는 이유만으로 가격
  셋업 후보를 차단하지 않고, 외국인·기관 확인은 `flow_stars` 가점으로 유지
- 안전: 가격 셋업, RSI 추격, 낙하 칼날, 임박 이벤트, 갭, Risk는 그대로 차단
- 안전 보완: 신규 진입 arm은 개장 후 10분까지만 허용한다. 늦은 배포·재시작은
  `late-entry-window`로 막고, 기존 포지션 청산은 장중 계속 평가한다
- 배포 시각: 2026-08-20 13:47 KST automation 배포, 13:50 KST n8n MCP 검증·게시
- 운영: `main` `571d34c`까지 푸시. automation healthy, `TRADING_ENABLED=false`,
  n8n draft/active version 동일, 16개 노드 검증 통과, MCP 공개 유지

### 오후 universe 랭킹을 KRX 전일 대금으로 전환

- 기록 시각: 2026-08-20 11:38 KST
- 구멍: Toss `MARKET_TRADING_AMOUNT duration=realtime`는 당일 장중 대금이라
  전일 확정 모집단과 갈라진다. 오전 freeze 15종을 오후에 그대로 쓰면 소스
  전환이 안 된다
- 동작: 서울 12:00부터 유가 `stk_bydd_trd` + 코스닥 `ksq_bydd_trd`의 직전
  KR 영업일 `ACC_TRDVAL` 상위 100. 6자리 숫자 종목만. Toss `stocks()`로
  STOCK·보통주·정지 필터 유지. `ranking_source`로 오전 Toss cache와 분리.
  키 없음·401·빈 블록은 fail-closed, Toss 폴백 없음
- 운영: 반영함. 2026-08-20 11:38 KST `main` `ca3957c` automation 재빌드·재생성.
  health `healthy`, restart 0, `TRADING_ENABLED=false`. `KRX_API_KEY` 주입
  확인(값 미출력). 12:00 KST cycle부터 KRX 전일 대금. 오전 Toss 15종은
  `ranking_source`가 달라 재사용하지 않음

### 유니버스 멤버십에서 가격 셋업 분리

- 기록 시각: 2026-08-20 10:15 KST
- 구멍: 09:00 성공 `selected_count=0`이 서울일을 freeze해 cycle 관측이 0.
  컬렉터 장애 아님
- 동작: 완결 200봉 적격 최대 15가 membership. 가격 setup은 BUY 게이트.
  선정 0종은 freeze하지 않음
- 운영: 반영함. 2026-08-20 10:15 KST `main` `eb5aa03` 푸시 후 `automation`
  재빌드·재생성. health `healthy`, restart 0, `TRADING_ENABLED=false`.
  다음 1m(10:20)부터 0종 cache 무시하고 적격 15 재선정

### 장전 Hermes 초보자용 설명과 결측 의미 교정

- 기록 시각: 2026-08-20 09:12 KST
- 동작: 장전 결론을 먼저 말하고 RISK_OFF·NEUTRAL 등 전문용어를 쉬운 말로
  풀어 설명. 평가·승인 종목 수와 핵심 차단 사유, 데이터 상태를 4~6문장으로 요약
- 의미: `missing:*`와 `completed-daily-candles(n/200)`만 실제 데이터 부족으로
  설명. `missing-price-setup`, `flow-not-confirmed`, `event-imminent`는 각각 가격
  패턴·수급 반전 조건·임박 이벤트에 따른 정상 탈락이며 데이터 누락으로 표현 금지
- 범위: Python 직접 실행과 n8n 운영 workflow 자산에 동일 지침 반영
- 배포 시각: 2026-08-20 09:22 KST. automation 재빌드·재생성 후 healthy,
  n8n workflow import·publish·재시작. 게시 버전 active, 16 nodes/12 connections,
  초보자 설명·가격/수급 의미·장애/결측/조건 구분 문구 확인. `TRADING_ENABLED=false`

### Cycle Timeline 서울 24시·오늘 날짜

- 기록 시각: 2026-08-20 09:00 KST
- 동작: `/cycles` 시각을 `ko-KR` 12시간제 잘린 `04:07`이 아니라 서울 24시
  `16:07`로 표시. 날짜 필터 기본값은 최신 기록이 아니라 서울 달력 오늘
- 운영: 반영함. 2026-08-20 09:06 KST `main` `30b933b` 푸시 후 `timeline`만
  재빌드·재생성. health `healthy`, restart 0, `TRADING_ENABLED=false`,
  Tailscale `/healthz`·`/cycles` 200. 라이브 `/assets/cycles.js`에
  `hour12: false`·`seoulToday` 확인

## 2026-08-19

### 한국장 11:50 중간 paper 브리핑

- 기록 시각: 2026-08-19 21:19 KST
- 동작: 기존 다중분석 panel을 평일 11:50에도 실행. 예약·수동·인증 webhook 모두
  Toss 한국장 calendar를 먼저 확인하므로 휴장·calendar 장애에는 실행하지 않음
- 구분: queue context에 `midday`/`close`와 관측 시각을 저장. 중간 분석 prompt와
  Telegram은 미완결 장중 관측임을 명시하고 종가·일일 성과 확정을 금지
- 실행: Hermes no-agent poll을 11:50~11:59와 15:00~17:59 KST로 분리해
  중간 queue가 마감까지 지연되지 않도록 함
- 배포 시각: 2026-08-19 21:14 KST automation·Hermes analysis 재빌드,
  21:15 KST Hermes runner와 중간 poll cron 반영, 21:16 KST n8n import·publish·재시작
- 운영 확인: 2026-08-19 21:19 KST. automation·Hermes analysis healthy,
  n8n·main Hermes running, 전부 restart 0, `TRADING_ENABLED=false`.
  published workflow의 두 cron·세 calendar gate·error workflow 확인. panel queue 0,
  runner 빈 queue 무알림 exit 0

### 마감 paper 다중 분석 패널

- 기록 시각: 2026-08-19 18:40 KST
- 동작: 단일 Hermes 마감 분석을 GPT quant, Grok 4.6 Fast skeptic,
  Gemini 3.7 Flash Risk의 독립 분석·상호검토와 Hermes 최종 판정으로 교체.
  n8n은 cycle JSON을 DB queue에 넣고, Cursor 인증이 있는 main Hermes cron이
  read-only 모델 호출을 실행
- 감사: `daily_analysis_panels`와 `daily_analysis_opinions`에 panel 상태, 의견
  7건, 모델/provider, input/output/cache token을 idempotent 저장. 완성된 Hermes
  판정만 기존 Alertmanager→Telegram 경로로 전송
- 보안: n8n·terminal child에 Docker socket/Cursor credential/임의 shell 권한을
  추가하지 않음. `TRADING_ENABLED=false` 유지
- 배포 시각: 2026-08-19 19:56 KST automation 재빌드·재생성,
  19:57 KST PostgreSQL panel schema 초기화, 19:59 KST n8n import·publish·restart
- 운영 확인: 2026-08-19 20:04 KST. automation healthy/restart 0,
  n8n active/restart 0, `TRADING_ENABLED=false`. Hermes persistent runner와
  UTC `* 6-8 * * 1-5`(KST 15:00~17:59) no-agent cron 설치. queue 0 상태
  dry smoke는 모델·Telegram 호출 없이 exit 0
- 추가 기록: 2026-08-19 19:39 KST. main Hermes에서 GPT·Grok 4.6 Fast·
  Gemini 3.7 Flash의 실제 read-only JSON/token 응답 성공. Cursor CLI의 동시
  프로세스 경합을 피하도록 각 round 내부 호출은 순차 실행하고, round 사이의
  독립 분석→상호검토 경계는 유지
- 추가 기록: 2026-08-19 20:11 KST. 오늘 Rule/Hermes 마감 cycle을 test
  execution으로 다시 생성해 전체 panel을 수동 실행. 약 3분 18초에 7단계 완료,
  panel `succeeded`, 의견 7건, provider-reported total token 268,376을 DB에서
  확인. Hermes 최종 판정은 Alertmanager가 수락했고 runner exit 0

### Hermes 종목 판단에 cycle 시세·수급 스냅샷

- 기록 시각: 2026-08-19 17:25 KST
- 동작: advisor user JSON에 최근 완결 일봉 30·분봉 60·setup-v2·PIT 수급 요약.
  sidecar tool/Toss 직접 조회 없음. 한도 숫자만으로 승인하지 말라고 prompt 보강
- 운영: 반영함. 2026-08-19 17:34 KST `automation` recreate. health `healthy`,
  restart 0, `TRADING_ENABLED=false`. 라이브 이미지에 market prompt 확인

### OpenDART 당일 coverage 조기 고정 방지

- 기록 시각: 2026-08-19 17:20 KST
- 원인: 당일 00:01 수집 4건을 `SUCCESS`로 고정해 이후 329건으로 증가한
  OpenDART 접수를 재조회하지 않음
- 동작: 당일은 18:30에 갱신만 하고 checkpoint하지 않음. 다음 날 00:10에
  전일을 다시 전량 조회한 뒤에만 완료 고정하며, 같은 날 생성된 기존 조기
  checkpoint는 무시. 이벤트의 다음 세션 계산에는 실행 당일도 포함
- 검증: 조기 checkpoint 재조회, 당일 반복 갱신, 00:10/18:30 이중 스케줄
  회귀 테스트 포함 전체 332 테스트와 Ruff 통과
- 배포 시각: 2026-08-19 17:28 KST
- 운영: `main` `977f928`로 pit-collector만 재빌드·재생성. restart 0,
  `event_rows=742`, KIS 실패 0. 8월 19일 DB 공시는 4건에서 345건으로
  복구했고, 이후 추가된 당일 공시는 18:30 갱신·00:10 최종화 대상으로 유지

### 공식 프로젝트 용어집(Glossary) 구축

- 기록 시각: 2026-08-19 17:15 KST
- 동작: 시스템 아키텍처·안전, PIT 무결성, setup-v2.2 전략 규칙, 원장/손익 엔진,
  자동화·연동, 멀티에이전트 체계 용어를 총망라한 [`docs/glossary.md`](glossary.md)
  작성 및 주요 문서 연결
- 운영: 문서만, 배포 없음

### 1d 마감 일봉 cycle의 intraday review DB 연결 타이밍 수정

- 기록 시각: 2026-08-19 16:08 KST
- 동작: `_run_paper_cycle`에서 `interval=1d` 시 수행하는 `_intraday_review_for_day` 호출을
  `cycle_state` 저장소 close 이전(`ExitStack` 내부)으로 이동하여 `OperationalError: the connection is closed` 해결
- 운영: 반영함. 2026-08-19 16:05 KST `automation` 컨테이너 재빌드·재기동 완료

### Hermes 대화 조회 페이지

- 기록 시각: 2026-08-19 16:45 KST
- 동작: `/hermes`가 `automation_run_logs`의 `hermes_trade`·`market_scan`·`daily`를
  읽는다. 종목 판단은 기존 `rationale`. 장전/마감은 이제 `details.assistant`에
  응답 본문(최대 4000자). 요청 JSON·secret은 계속 안 넣음. 과거 장전/마감은
  token만 있어 본문 없음으로 표시
- 운영: 반영함. 2026-08-19 17:05 KST `timeline` recreate. `/healthz` 200,
  restart 0, healthy. `/hermes` 200. API `hermesConversations` 58건

### KIS 최신 세션 원장 지연 보완

- 기록 시각: 2026-08-19 16:26 KST
- 원인: KIS 응답은 8월 19일까지 정상인데 `session_index`를 DataGo 시세
  원장에만 의존해 원장 최신일인 8월 14일 이후 행을 폐기
- 동작: DataGo 마지막 세션 이후 완료일까지 Toss KR 캘린더가 확인한 영업일만
  연속 인덱스로 확장. 휴장일은 계속 제외하며 KRX 수동 import도 같은 계산 사용
- 검증: 전체 328 테스트, Ruff, 실제 KIS/Toss 격리 smoke. 임시 DB에
  8월 14·18·19일을 인덱스 1·2·3으로 저장했고 실패 0,
  `TRADING_ENABLED=false` 확인
- 추가 기록: 2026-08-19 16:36 KST. 신규 상장 보통주의 영숫자 6자리
  단축코드를 허용하고, 금액이 빈 과거 행은 제외하며 비정상 숫자는 종목 단위로
  격리. KIS 실조회에서 엔비알모션 `0004V0` 30행·최신 8월 19일 확인
- 배포 시각: 2026-08-19 16:40 KST
- 운영: `main` `72cece4`까지 푸시하고 pit-collector만 재빌드·재생성.
  restart 0, `flow_rows=253`, `AVAILABLE_FIRST_OBSERVED`, 실패 0. PostgreSQL에
  KIS 8월 18일 328종·19일 329종을 확인했고 `0004V0`도 두 세션 모두 저장

### setup-v2 universe membership 강화

- 기록 시각: 2026-08-19 15:15 KST
- 동작: 거래대금 최대 100개를 정적 적격 보통주 Top 30으로 재랭크하고
  `TOP_GAINERS` 선정 영향을 제거. 가변 계좌 Risk는 BUY 실행 단계에만 유지
- 장애 계약: 랭킹·metadata·가격 데이터 오류는 성공 0종과 분리해 실패·재시도.
  정상 이력 부족·가격 setup 불일치만 정상 탈락 및 0종 cache 허용
- 추적: `dynamic_universe_decisions.eligible_rank`를 idempotent migration으로
  추가. raw amount rank와 함께 순서 감사 provenance로 보존. metadata/config/
  candle snapshot이 없으므로 exact replay는 아직 지원하지 않음
- Risk 계약: universe 정적 규칙의 Python/n8n policy v2 parity를 맞추고,
  기존 BUY 실행 차단 규칙은 유지
- 추가 기록: 2026-08-19 15:44 KST. 최대 100회의 순차 n8n 호출을 피하도록
  universe 정적 membership은 로컬 검증으로 고정. 실제 BUY·SELL만 n8n Risk를
  사용하며 trade는 기존 policy v1, 선택적 universe 호환 계약은 v2로 분리
- 배포 시각: 2026-08-19 16:04 KST
- 운영: `main` `bea6203`까지 푸시하고 automation을 재빌드·재생성. health
  `healthy`, restart 0, `TRADING_ENABLED=false`; 실행 이미지에서 로컬 universe
  Risk와 원격 trade Risk 경계를 확인. PostgreSQL `eligible_rank` migration 및
  컬럼 확인 완료. 당일 기존 성공 cache는 유지해 새 선정은 다음 서울 거래일 적용

### Cycle 카드 메트릭·사유 한 줄

- 기록 시각: 2026-08-19 14:56 KST
- 동작: 종목/신호/체결/실패를 한 줄. 신호 mint·체결 amber·실패 red는 0 초과만.
  idle 사유와 퍼널 건수를 details summary 한 줄에 합침
- 운영: 반영함. 2026-08-19 16:22 KST `timeline` recreate. `/healthz` 200,
  restart 0, healthy. 라이브 `/assets/cycles.js`에 `cycle-funnel-n` 확인

### Cycle/장부 타임라인 compact UI

- 기록 시각: 2026-08-19 14:40 KST
- 동작: 실행흐름 row·KPI·히어로 높이 축소. 배경 그리드·ambient 제거.
  universe 스파크라인 28px
- 운영: 반영함. 2026-08-19 14:50 KST `timeline` recreate. `/healthz` 200,
  restart 0, healthy. Tailscale `100.74.208.69:19094` `/cycles` 200

### 동적 universe vs setup-v2 교차토론

- 기록 시각: 2026-08-19 13:55 KST
- 동작: agy 수정채택. 08:30 freeze·눌림-only 철회. 합의는
  [`docs/2026-08-19/universe-strategy-debate.md`](2026-08-19/universe-strategy-debate.md)
- 운영: 문서만. 장중 코드·배포 없음

### setup-v2 가격 후보 기반 장중 universe

- 기록 시각: 2026-08-19 13:48 KST
- 동작: 거래대금·상승률 랭킹 종목 중 직전 완결 일봉 200개의 pullback 또는
  oversold reversal 통과 종목만 RiskManager 후보로 사용. 최대 15종을 서울
  거래일 동안 고정하며 부족분을 급등 종목으로 채우지 않음. 0종도 정상 cycle
- 추적: 기존 보유 종목은 선정 밖이어도 SELL 경로 유지. 후보별 가격 setup
  부족·평가 실패 사유를 `dynamic_universe_decisions`에 기록
- 배포 시각: 2026-08-19 13:51 KST
- 운영: `main` `5bf0f24`로 `automation`만 재빌드·재생성. health `healthy`,
  restart 0, `TRADING_ENABLED=false`, `/healthz` 200. 13:55 Rule/Hermes 1m은
  둘 다 succeeded, 실패·API 오류 0. 당일 기존 성공 universe cache는 보존해
  새 가격 필터의 첫 운영 선정은 다음 서울 거래일에 실행

### changelog 시각 기록 규칙

- 기록 시각: 2026-08-19 13:30 KST
- 동작: 이후 changelog 작성·추가 시 실제 사건 또는 관측 시각을 KST로 기록
- 운영: 프로젝트 규칙과 문서 형식만 변경. 서비스·DB·매매 상태 변경 없음

### paper 타임라인 빈 장부 기동

새 Rule/Hermes 세대는 체결 0인데 타임라인이 fills를 요구해 컨테이너가 죽고
Tailscale 19094가 502였다.

- 동작: 체결 없으면 오늘(또는 cycle 날짜) 초기현금 하루. 페이지 유지
- 운영: 09:49 KST `9a0812e` `timeline` 재빌드·재기동. health `healthy`,
  restart 0, `TRADING_ENABLED=false`, `/healthz` 200, days 1.

### 1m v2 일봉 미달을 skip으로 유지

Hermes shared snapshot이 v2 후보를 다시 만들 때 완결 일봉 200 미달을
종목 오류로 올려 n8n warning이 반복됐다. 장중 1m는 동적 유니버스 일봉을
안 넣어서 0/60행이 나왔다.

- 동작: 재생성도 `setup-v2:missing:`은 skip. 1m v2 prepare가 일봉 200 수집
- 운영: 09:31 KST `e9898e5` `automation` 재빌드·재기동. health `healthy`,
  restart 0, `TRADING_ENABLED=false`, healthz 200. n8n daily webhook은 안 침.

## 2026-08-18

### 마감 리포트 당일 1m 퍼널

15:40 마감 Hermes가 1d cycle의 `no-crossover`만 읽고 장중 v2 판정을
놓치던 구멍을 막았다. 같은 서울 일자 1m `cycle_insight`를 모아
체결·마지막 사유를 `intradayReview`로 넘긴다. v2 무신호 idle은
`no-crossover`가 아니라 `v2-idle`이다.

- 동작 변화: 마감 JSON `dailyReview`, 텔레그램 당일 1m 한두 줄
- 운영: 코드만, 배포 대기

### Rule/Hermes paper 실험 세대 전환

15:40 마감 workflow 성공 후 기존 Rule/Hermes 자료를 삭제하지 않고
`rule-v1-20260818`·`hermes-v1-20260818`로 archive했다. 2026-08-19 시작
활성 계정은 각각 초기현금 1,000,000원, 체결·보유 0으로 생성했다. 전환 전
복구 dump를 만들었고 paper MCP 및 DB 불변식을 재검증했다.

운영: `TRADING_ENABLED=false` 유지. KIS 수급 6세션 미충족 시 BUY 0건 정상.

### 장전 분석 setup-v2.2 정렬

08:30 시장 스캔의 종목 후보를 MA20/60·20일 모멘텀 랭킹에서 setup-v2.2로
교체했다. 시장 레짐은 참고 정보로 유지하되, 후보는 200개 완결 일봉의
눌림/RSI 반전과 PIT 수급·이벤트를 모두 평가한다. 보고서는 승인 후보뿐 아니라
스캔·평가·차단 수와 상위 차단 사유를 표시한다. Hermes도 MA 점수를 새 후보
근거로 만들지 않고 v2 셋업·수급·데이터 누락만 해석한다.

### setup-v2.2 독립 진입·청산 상태기계

setup-v2가 MA 신호를 뒤에서 거르던 구조를 제거했다. 전일 완결 일봉이 직접
후보를 만들고 다음 세션 첫 완결 1분봉 시가에서 갭을 재검사한 뒤, 실제
equity·cash·open/cluster heat로 정수 수량을 계산한다. 0주는 1주로 올리지 않는다.

- 구조손절: 신호 일봉 저가와 ATR14 1.5배 중 넓은 거리
- paper 마찰: 진입·청산 각각 5bps 불리 적용
- 청산: 완결 1분봉 저가가 stop을 터치하면 다음 완결봉 시가
- 눌림 무효: 완결 일봉 종가가 사전등록 MA50 아래
- 영속: 포트폴리오별 setup, stop, planned heat, cluster, pending exit
- 동시 후보: fill 전에도 heat·cash를 예약해 같은 cycle 중복 사용 차단
- 이벤트: 날짜 없는 사전예고는 실제 blocking 공시 전까지 신규진입 차단
- 기존 MA 포지션: 가짜 stop을 소급 생성하지 않고 legacy-unmanaged로 격리

Cursor 1차안의 RSI70·10일 청산은 근거 없는 휴리스틱이라 철회했다. 1분 MA
BUY/SELL과 time exit은 v2.2 실행 경로에 없다. 281개 회귀테스트와 Cursor
재검토를 통과했다.

운영: 13:22 KST `4bdf516`까지 푸시하고 `automation`을 재빌드·재기동했다.
health `healthy`, restart count 0, v2.2 모듈 로드를 확인했다. KIS 수급
6세션 전에는 BUY 0이 정상이며, `TRADING_ENABLED=false` 유지.

배포 직후 기존 MA 보유분에 v2 plan이 없어 n8n cycle이 20/20 실패했다.
구형 포지션은 자동청산하지 않고, 보유 중에는 포트폴리오 신규 BUY를 차단한다.
이 상태는 데이터 오류가 아닌 정상 `setupV2Blocked`로 기록한다.
Hermes shared snapshot 재생도 legacy 차단을 후보 재생성보다 먼저 적용한다.

### 타임라인 종목 Toss 링크

보유·체결·비교·판단·오류·1분봉 화면의 국내 6자리 종목을 클릭하면
`https://www.tossinvest.com/stocks/A{종목코드}/order`로 이동한다. 해외 코드와
비종목 값은 링크로 만들지 않는다.

### KIS 종목별 수급 first-observed PIT

종목별 외인/기관 수급 공식 소스가 없어 setup-v2 BUY가 fail-closed였다.
한국투자증권 Open API `FHPTJ04160001`로 완료 세션만 저장하고, 첫 관측
`available_at`은 `INSERT OR IGNORE`로 고정한다.

- 동작: `collect-kis-flow`, pit-collector 15:40 KST 이후 당일 포함
- 운영: 11:54 KST `pit-collector` 재빌드·재기동 완료. Infisical prod의
  `KIS_APP_KEY`/`KIS_APP_SECRET`이 주입됐고 `TRADING_ENABLED=false`를 확인했다.
  Docker 수집 DB에는 검증된 로컬 `market_symbols` 200종목만 멱등 동기화했다.
- 운영: 12:03 KST `automation`도 재빌드·재기동했다. 실행 이미지에서
  setup-v2 게이트와 `setupV2Blocked` funnel을 확인했고 health는 정상이다.
  수급 0행 상태이므로 현재 신규 BUY는 fail-closed다.

## 2026-08-14

### Agent 성과 리뷰 교차토론 기록

Cursor가 성과·운영을, agy가 시장·전략을 검토하고 서로 반론했다. agy의
외부시장 수치·URL은 독립 검증 실패로 철회했으며, 날짜 폴더에 초안·반론·최종
결정을 보존했다. 장중 파라미터 변경 금지와 한 거래일 한 변수 원칙에 합의했다.

운영: 문서만 반영. 전략·리스크 값·DB·서비스 변경 없음.

### Infisical machine token 비출력 규칙

universal-auth 로그인 성공 시 CLI가 access token을 stdout에 출력할 수 있었다.
machine identity 값은 `.env`에서 읽되 로그인 출력은 메모리 변수로만 캡처하고,
노출된 token은 폐기·회전 전까지 사용하지 않도록 프로젝트 규칙을 강화했다.

운영: 규칙만 반영. Infisical secret·DB·서비스 변경 없음.

### DB 접속정보 Infisical 단일 원천

agent가 실행 중인 container 환경에서 DB 접속정보를 유추할 수 있었다. 프로젝트
규칙에 환경별 DB 접속정보는 Infisical에서만 주입하고, 인증 불가 시 다른 원천으로
우회하지 않도록 명시했다.

운영: 규칙만 반영. secret·DB·서비스 변경 없음.

### Herdr 역할별 worktree 운영

Codex·Cursor·agy가 같은 checkout을 공유해 변경 경계가 흐려졌다. 루트
`AGENTS.md`, 중앙 작업판, 결정 기록을 추가하고 역할별 branch/worktree를
표준으로 정했다.

운영: 개발 환경 구성만. 거래·n8n 서비스 변경 없음.

### 장중 특이사항 Telegram JSON·슬롯 거부 도배

성공한 1분 사이클이 `특이사항 Telegram`에서 `JSON parameter needs to be
valid JSON`으로 매 5분 critical이 났다. jsonBody `{ ...$json }` spread가
원인이다. `rule`/`hermes`를 노드 이름으로 명시한다.

슬롯이 꽉 찬 뒤 continuation BUY가 `max-open-positions`를 매 사이클
찍어 Telegram이 거부 목록으로 도배됐다. 이 코드만 특이사항에서 뺀다.
RiskManager 판단·audit 기록은 그대로다.

운영: 2026-08-14 15:09 KST automation 재빌드. n8n `toss-trader-intraday-paper`
import 후 재활성화·n8n 재시작. live nodes spread 없음. 15:15 정규 실행
`success`. `TRADING_ENABLED=false`.

### paper 포지션 슬롯 확대·손실 시 청산 허용

- 최대 동시 보유 종목을 5종에서 10종으로 확대
- `daily-loss-limit`은 신규 `BUY`만 차단
- 일일 손실률이 -3% 이하라도 보유 포지션 `SELL`은 허용

### 무신호 원인 (`idleReason`)

공용 Hermes가 `toss_paper_status`로 신호 수·체결만 보고 현금 대기를
자금 부족으로 오해하던 구멍을 막았다.

- `paper_cycle_runs.cycle_insight` JSON 저장
- 사이클 퍼널: scanned / evaluated / noCrossover / sellNoPosition /
  alreadyHeld / signals / riskRejected / fills
- 종목별 `symbolStates`: close, MA short/long, above|below
- status에 조회 시점 `cash`, `cashWeight`, `openPositionCount`
- 데드크로스인데 보유 없으면 `sell-no-position` (예전엔 신호만 버리고 끝)
- SOUL: `signals=0`이면 현금 탓하지 말고 `idleReason`을 읽는다

운영: 같은 날 오전 automation·paper-mcp 재빌드. 수동 1분 사이클 확인.
19종 스캔, 신호 0, `idleReason=no-crossover`. 삼성전자 1분 MA short < long.

상세: [`paper-mcp.md`](paper-mcp.md).

### 1분 trend continuation

1분봉 신규 골든크로스만 사면 이미 상승 정렬인 종목은 현금으로 남는다.
장중 1분 매수에 일봉 필터를 붙였다. 슬롯 5·수량 1주는 그대로다.

진입 (교차가 없을 때):

1. 일봉 `close > MA20 > MA60` 이고 20일 모멘텀 > 0 (`RISK_ON`)
2. 1분 `close > MA20 > MA60`
3. 그 종목을 아직 안 들고 있음
4. 종목당 한국 날짜 기준 하루 1회 (`…-cont-YYYY-MM-DD`)

이미 보유면 신호 폐기, `already-held`. 5종 한도면 신호는 나고
`max-open-positions`로 거부된다. 일봉 60개가 없으면 저장된 일봉을 쓰고,
모자라면 그때만 일봉 60개를 수집한다. 마감 일봉 사이클에는 이 경로 없음.

운영: 2026-08-14 10:22 KST automation·paper-mcp 재빌드. SOUL 반영 후
공용 hermes 재시작. 수동 1분 사이클 rule·hermes 각 19종, 신호 0, 체결 0.
`idleReason=no-crossover` (already-held 1, no-crossover 18). MA above 7 /
below 11 / equal 1. `TRADING_ENABLED=false`. paper-mcp healthz tools=3.
