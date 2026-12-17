# 배치 작업 및 데이터 동기화 가이드

## 개요

집토리 서비스의 데이터를 최신 상태로 유지하기 위한 배치 수집/갱신 파이프라인과 Railway↔로컬 DB 동기화 워크플로우.

---

## 1. 배치 수집 파이프라인

### 구조

```
batch/
├── run.py                    # CLI 진입점 (--type trade|quarterly|annual)
├── config.py                 # DB URL, API 키, rate limit
├── db.py                     # DB 연결 헬퍼
├── logger.py                 # 로깅 + BatchResult
├── verify.py                 # 배치 후 검증 쿼리
├── sync_from_railway.py      # Railway → 로컬 동기화
├── initial_collect.py        # 비수도권 초기 수집 (체크포인트 분할)
├── nationwide_codes.py       # 전국 시군구 코드 목록
├── trade/                    # 거래 데이터 (12시간 간격)
│   ├── collect_trades.py     # API 수집 (RTMSDataSvc)
│   ├── load_trades.py        # 중복 제거 후 DB 적재
│   ├── recalc_price.py       # apt_price_score 재계산
│   └── enrich_apartments.py  # 신규 아파트 등록 + 건물정보 보충
├── quarterly/                # 시설 데이터 (분기별)
│   ├── collect_facilities.py # 시설 6종 API 수집
│   ├── update_facilities.py  # facilities 테이블 UPSERT
│   └── recalc_summary.py     # BallTree 집계 + 안전점수
└── annual/                   # 인구/범죄 (연 1회)
    ├── collect_stats.py      # KOSIS 인구 + 경찰청 범죄
    └── update_stats.py       # population/crime 테이블 갱신
```

### 스케줄

| 배치 | 주기 | GitHub Actions | 대상 DB |
|------|------|---------------|---------|
| Trade (거래) | 12시간 | `batch-trade.yml` (`0 3,15 * * *`) | Railway |
| Quarterly (시설) | 분기 첫째날 | `batch-quarterly.yml` (`0 18 1 1,4,7,10 *`) | Railway |
| Annual (인구/범죄) | 1월 15일 | `batch-annual.yml` (`0 19 15 1 *`) | Railway |
| 초기 수집 (비수도권) | 매일 | `batch-initial-collect.yml` (`0 15 * * *`) | Railway |

### 거래 수집의 시간 예산 (2026-08-17)

거래 수집은 **35분 예산**(`COLLECT_BUDGET_MINUTES`) 안에서만 돌고, 초과하면 남은 시군구를
남긴 채 **정상 반환**한다. 예외를 올리거나 프로세스가 죽으면 메모리에 모아둔 수집분이 전량
날아가기 때문이다 — 적재는 수집이 반환한 **뒤에** 일어난다. 월 단위 재수집은 적재 시점의
dedupe 로 멱등이라, 남긴 몫은 다음 런이 그대로 이어받는다.

**왜 이 장치가 생겼나.** 같은 작업량(254 시군구 × 1개월)이 8/16 에는 수집 9분 12초로 끝났는데
8/17 에는 59분을 넘겨 60분 벽에서 강제 종료됐다. 작업량 증가가 아니라 **실패 경로가 비싸서**
생기는 폭발이었다:

| | 값 |
|---|---|
| 정상 콜 | 1.09초 (508콜 / 552초) |
| 실패 콜 (이전: timeout 30 × retries 3 + 백오프) | **92초** |
| 60분 초과 조건 | 508콜 중 **33콜(6%)** 만 재시도 소진 |

세 가지를 함께 바꿨다.

- **실패를 보이게** — `_call_api` 가 실패 사유를 로그하고 `CollectStats` 가 실패 콜을 집계한다.
  이전에는 예외를 삼키고 `None` → `[]` 로 흡수해 **로그가 한 줄도 남지 않았다.** 성공으로 끝난
  런조차 일부 시군구를 통째로 빠뜨렸는지 사후 확인이 불가능했다.
- **실패 비용 축소** — `timeout 15` × `retries 2` + 백오프 → 최악 콜 **31초**(이전 92초).
- **시작 오프셋 회전** — 시군구 코드가 오름차순이라 예산에 걸려 잘리는 쪽은 **항상 비수도권**이다.
  고정되면 그 지역만 결손이 누적되므로 런마다 시작 지점을 옮긴다(날짜+오전/오후 기반, 상태 저장 없음).

**`timeout-minutes` 는 60을 유지한다.** 올리는 건 증상 처리다 — 루프에 상한이 없으면 120분도
넘길 수 있고, 넘기면 여전히 전량 손실이다. 예산 35분 + 체크 간격 초과분 최대 1분(시군구당 2콜 ×
31초) + 후속 단계 약 7분 = **약 43분**이라 60분 안에 여유가 있다.

실패율이 `COLLECT_FAILURE_WARN_RATIO`(5%)를 넘으면 수집 요약에 경고가 남는다 — 예산 초과의
선행 지표다. 배치 요약의 `거래 데이터 수집` 행에도 `예산 초과 N/M 지점 중단 · 실패 N콜(N%)`
형태로 실린다(설계된 동작이라 실패로 올리지 않는다).

### 연결 불가 조기 중단 (2026-10-12)

연속 실패가 **`COLLECT_ABORT_CONSECUTIVE_FAILURES`(6콜 = 시군구 3곳 × 매매·전월세, 최악 약
3분)** 에 닿으면 API 에 닿지 못하는 회차로 보고 수집을 접는다. 성공 콜이 끼면 카운터가 리셋돼
정상 회차의 산발 실패에는 걸리지 않는다. 중단은 예산 초과와 같은 **정상 반환**이라 그때까지
수집분은 적재되고 남은 몫은 다음 런이 이어받는다. 다만 예산 초과와 달리 **`거래 데이터 수집`
단계를 `failed` 로 기록**해 배치 종료 코드 1 → 워크플로 failure → 알림이 온다.

**왜 이 장치가 생겼나.** 9/20~10/12 약 44회 중 10회가 `apis.data.go.kr` **ConnectTimeout
100%** 로 35분 예산을 다 쓰고 0건 적재했는데, 워크플로는 success 로 끝나 아무도 몰랐다.

| 관찰 | 의미 |
|---|---|
| 실패는 항상 0% 아니면 100% (부분 실패 회차 없음) | 회차 단위로 결정되는 원인 |
| 러너 리전 5곳에 분산, 같은 리전에 성공 회차도 있음 · 시각 무관 | 리전·시간대 문제가 아님 |
| 같은 회차의 pip 설치·Railway DB 쓰기는 정상 | 러너 네트워크 전체가 아니라 data.go.kr 만 불가 |
| data.go.kr 은 단일 IP(27.101.236.63), 국내에서는 0.03초 연결 | API 자체는 정상 |

추정 원인은 **러너 출발 IP 가 data.go.kr 방화벽에 조용히 드롭**되는 것이다(미확증). 확증을 위해
워크플로의 `Diagnose data.go.kr reachability` 스텝이 매 회차 러너 공인 IP 와 연결 결과를 남긴다
— 실패 회차의 IP 와 짝지어 보면 된다. 8월(#238 시점)의 실패는 콜의 6% 수준의 부분 실패라
이번 양상과 다르다. 9/4~9/15 의 60분 취소 회차들도 같은 원인으로 추정된다(강제 종료로 Python
로그가 남지 않아 미확인).

### 비정상 응답·원천 0건 검출 (2026-11-30)

HTTP 200 이라도 정상 형식이 아니면 실패다. 두 겹으로 잡는다.

| 단위 | 조건 | 처리 |
|---|---|---|
| 호출 | `resultCode` 가 `00`/`000` 이 아님(게이트웨이 형식 `errMsg`·`returnReasonCode` 포함), XML 파싱 불가 | 사유·본문 발췌를 `비정상 응답` 경고로 남기고 **실패 콜**로 집계 → 위 연속 실패 중단에 연결 |
| 월 | 지난달 이전 한 달의 정상 응답이 `COLLECT_EMPTY_MONTH_MIN_CALLS`(100콜) 이상인데 수집 0건 | `원천 이상 의심` 경고(응답 샘플 포함) + `거래 데이터 수집` 단계 `failed` |

**왜 이 장치가 생겼나.** 11/28 08시~11/30 07시(KST) 5회차가 호출 약 1,030건·실패 0·수집
0건으로 **success** 처리됐다(11/29 1회만 503 연속으로 failed). 예전 `_parse_xml` 이 비정상
응답을 로그 없이 `[]` 로 바꿨고, 런 전체 0건도 성공이었다. 조사 결과(11/30):

| 가설 | 판정 | 근거 |
|---|---|---|
| 코드 변경 | 기각 | 같은 커밋(a9b0762) 직전 회차는 62,441건 수집 |
| 키 차이·만료 | 기각 | GH 시크릿 3개의 sha256 이 로컬 키와 일치, 로컬은 정상 |
| 러너 IP 차단 | 기각 | 진단 스텝 연결 정상, 11/30 해외 러너에서 같은 키로 정상 응답 |
| 원천 일시 장애 | 추정 | 게이트웨이 오류는 HTTP 403(→ 기존에도 경고가 남는다) 인데 경고 없음 = HTTP 200 |

응답 본문 증거가 없어 원인은 확증하지 못했다 — 이 장치가 다음에는 샘플을 남긴다.

- **정상 0건과의 구분**: 데이터가 없을 때도 API 는 `resultCode 000` + `<items/>` +
  `totalCount 0` 을 준다(미래 월·없는 코드·잘못된 월 모두 동일, 실측). 그래서 호출 하나로는
  판정할 수 없고 월 단위로 본다.
- **이번 달 제외**: 월초에는 이번 달이 전 지역 0건이 정상이다. `COLLECT_LOOKBACK_MONTHS=0`
  이면 판정할 지난달이 없어 이 검출은 동작하지 않는다.
- **기준 100콜**: 실측(2026-08~10) 지난달 매매·전월세 모두 0건인 시군구는 259곳 중 30~35곳
  (최대 70콜). 회전 순서상 몰려 있어도 넘지 않고, 한 달 호출 수(약 518콜)보다는 충분히 작다.
- **일회성 도구는 아직 무음이다**: `initial_collect`·`backfill_trades`·`recollect_history`·
  `backfill_dealing_gbn` 은 하위 호환 래퍼 `_parse_xml`(행만 반환)을 쓴다. 전환은 별도 작업.

### 순회 순서 — 지난달 굶주림 방지 (2026-12-17)

수집은 **회전된 시군구마다 대상 월을 연달아**(시군구 → 월) 부른다. 예산이 잘려도 빠지는 것은
뒤쪽 일부 시군구(모든 월)이고, 시작 오프셋 회전이 다음 회차에 그 지역부터 다시 돈다.

**왜 바꿨나.** 예전 순서는 '최신 월 전체 → 지난달 전체' 였다. 12/13 부터 러너에서
`RemoteDisconnected` 실패가 11~14%(12/12 까지 0%) 나며 35분 예산이 172~272/516 지점에서
소진됐고, 12월도 다 못 돈 채 끝나 **11월은 12/13 이후 한 번도 수집되지 않았다.** 예산 초과는
설계상 success 라 알림도 없었다. 12/17 전국 대조(API 전체 행 vs DB): 11월 미적재 매매 879·
전월세 2,729건, 계약일 하순(지연 신고)에 편중. 같은 API 를 로컬에서 516콜 불러 실패 0 —
끊김 원인(러너 쪽/원천 쪽)은 미확정이다.

- 수집 요약에 `월별 진행: 202612 n/258 · 202611 n/258` 이 남고, 예산 초과 메모에도 실린다.
  한 지점도 못 돈 달은 0 으로 표시된다.
- 빠진 구간 회수는 `batch.trade.recollect_history`(월 단위 멱등 재수집)로 한다.
- **별도 구조 문제(미처리)**: 적재 중복키 `(시군구, 단지명, 면적, 층, 계약일, 금액)` 에 동·월세가
  없어 법인 일괄매입(같은 날·층·금액 여러 동)·보증금이 같은 월세 계약이 1행으로 합쳐진다.
  11월 기준 매매 604·전월세 2,805행. UNIQUE 제약 변경이 필요해 설계부터 따로 한다.

### CLI 실행 방법

```bash
# Trade: 거래 데이터 증분 수집 → 적재 → 가격 점수 재계산 → 신규 아파트 보충
.venv/bin/python -m batch.run --type trade

# Quarterly: 시설 수집 → DB 갱신 → BallTree 집계
.venv/bin/python -m batch.run --type quarterly

# Annual: 인구/범죄 수집 → DB 갱신
.venv/bin/python -m batch.run --type annual

# Dry-run (수집만, DB 적재 안 함)
.venv/bin/python -m batch.run --type trade --dry-run

# 비수도권 초기 수집 (일 900콜 제한)
.venv/bin/python -m batch.initial_collect --max-calls 900
```

### 로컬에서 Railway DB에 직접 실행

```bash
DATABASE_URL=$RAILWAY_DATABASE_URL .venv/bin/python -m batch.run --type trade
```

---

## 2. 데이터 수집 범위

### 거래 데이터 (trade_history / rent_history)

| 구분 | 시군구 수 | 기간 | 건수 |
|------|----------|------|------|
| 수도권 (서울/경기/인천) | 74개 | 2016~2026 (10년) | 매매 236만 + 전월세 553만 |
| 비수도권 (부산~제주) | 165개 | 2023~2026 (3년) | 수집 진행 중 |
| **전국 합계** | **239개** | | **830만+** |

### 비수도권 초기 수집 진행 상황

- **전체**: 6,600쌍 (165개 시군구 × 40개월)
- **일일 한도**: API 1,000콜 → 450쌍/일
- **완료까지**: 약 14일
- **체크포인트**: `common_code` 테이블 (`group_id='initial_collect_checkpoint'`)에 저장
- GitHub Actions가 매일 자동 실행하여 Railway DB에 적재

### API 정보

| API | 용도 | Rate Limit |
|-----|------|-----------|
| RTMSDataSvcAptTradeDev | 매매 실거래가 | 0.15초/건, 일 1,000콜 |
| RTMSDataSvcAptRent | 전월세 실거래가 | 0.15초/건, 일 1,000콜 |
| data.go.kr (시설) | 병원, CCTV, 편의점 등 | 0.2초/건 |
| KOSIS | 인구/범죄 통계 | 2초/건, 일 120콜 |

---

## 3. Railway ↔ 로컬 동기화

### 동기화 방향

```
GitHub Actions → Railway DB (프로덕션, 마스터)
                     ↓ 동기화
               로컬 DB (개발/테스트)
```

Railway가 마스터 DB. 배치는 Railway에 직접 적재하고, 로컬은 필요 시 동기화.

### 동기화 모드

| 모드 | 명령 | 소요 시간 | 용도 |
|------|------|----------|------|
| **증분** (기본) | `.venv/bin/python -m batch.sync_from_railway` | **수 초** | 배치 후 신규 건만 동기화 |
| **전체** | `.venv/bin/python -m batch.sync_from_railway --mode full` | **~9분** | 스키마 변경, 전체 재동기화 |

### 증분 동기화 원리

1. `common_code` 테이블에서 마지막 동기화 시각 조회 (`group_id='sync_checkpoint'`)
2. Railway에서 `created_at > 마지막 시각`인 행만 SELECT
3. 로컬에 INSERT
4. 동기화 시각 갱신

### 전체 동기화 원리

1. `pg_dump`로 Railway DB 백업 (455MB custom format)
2. `pg_restore`로 로컬 DB에 복원 (--clean --if-exists)
3. 정합성 검증 (건수 + 값 체크섬)

### 정합성 검증 — 건수만으로는 부족하다 (2026-08-22)

**행 수가 같아도 값이 다를 수 있다.** `rematch_bad_mappings.py` 로 Railway 매핑 653건을
교정한 뒤 로컬·Railway 가 둘 다 44,718행이었는데 `pnu` 는 23건 달랐다. 당시 검증은
`COUNT(*)` 만 비교해 `[OK]` 를 찍었고, 그 표시만 보면 드리프트를 놓친다.

→ 값이 바뀌는 테이블은 **md5 집계 체크섬**을 함께 본다(`build_checksum_sql`).
건수가 같은데 체크섬이 다르면 `[값 불일치]` 로 표시하고 경고를 남긴다.
988,082행도 초 단위로 끝나며, 44,718행 중 1건만 달라도 잡는다(실측).

### 동기화 모드별 값 갱신 (아파트 관련 테이블)

`APT_SYNC_TABLES` 는 `created_at` 이 없어 PK 기반으로 동기화한다.

| mode | 동작 | 대상 |
|---|---|---|
| `missing_only` | Railway 에만 있는 PK 만 INSERT — **기존 행의 값은 갱신 안 됨** | `apartments`, `apt_facility_summary` |
| `upsert` | Railway 를 정본으로 **미러링**: UPSERT + 삭제 전파 | `trade_apt_mapping`, `apt_price_score`, `apt_safety_score` |

**upsert 는 삭제도 전파한다 (2026-08-25).** 종전에는 INSERT/UPDATE 만 해서, Railway 의
전체 재계산(`recalc_price` 는 `DELETE FROM apt_price_score` 후 재구축)이 지운 행이 로컬에
잔존했다 — 실측: 8/22 재매핑으로 거래를 잃은 PNU 23건의 낡은 점수가 로컬에만 남아 검증이
`[로컬 추가 +23]` 을 3일간 표시했다. 이제 Railway 에 없는 로컬 PK 를 지운다.
단, **Railway 스냅샷이 비어 있으면 삭제하지 않는다** — 원격 장애나 재구축 중간 상태일 수
있어 빈 스냅샷으로 미는 것은 데이터 유실이다.

**값이 갱신되는 테이블에 `missing_only` 를 쓰면 안 된다.** `trade_apt_mapping.pnu` 는
재매핑으로 바뀌므로 2026-08-22 에 `upsert` 로 전환했다. `apartments.bld_nm` 도 K-APT
적재로 갱신되지만 실측 드리프트가 0이라 유지했다 — 체크섬이 붙었으니 생기면 드러난다.

### 주의사항

- 전체 동기화 시 로컬 데이터가 Railway 데이터로 **완전 교체**됨
- `pg_dump` 버전이 Railway PostgreSQL 버전(18.x) 이상이어야 함
  - macOS: `brew install postgresql@18`
  - 경로: `/opt/homebrew/opt/postgresql@18/bin/pg_dump`
- 증분 동기화는 `trade_history`, `rent_history`만 대상 (created_at 컬럼 필요)
- `apartments`, `common_code` 등 다른 테이블 변경은 `--mode full` 필요

---

## 4. GitHub Actions 설정

### 필수 Secrets

Repository Settings > Secrets and variables > Actions:

| Secret | 설명 |
|--------|------|
| `RAILWAY_DATABASE_URL` | Railway PostgreSQL 연결 문자열 |
| `DATA_GO_KR_API_KEY` | 공공데이터포털 API 인증키 |
| `KAKAO_API_KEY` | 카카오 API 키 (시설 지오코딩용) |

### Secrets 설정 방법

```bash
# .env에서 직접 설정
grep RAILWAY_DATABASE_URL .env | cut -d= -f2- | gh secret set RAILWAY_DATABASE_URL
grep DATA_GO_KR_API_KEY .env | cut -d= -f2- | gh secret set DATA_GO_KR_API_KEY
grep KAKAO_API_KEY .env | cut -d= -f2- | gh secret set KAKAO_API_KEY
```

### 수동 실행

```bash
# 특정 워크플로우 수동 트리거
gh workflow run batch-initial-collect.yml
gh workflow run batch-trade.yml

# 실행 상태 확인
gh run list --workflow=batch-initial-collect.yml --limit 3

# 실행 로그 확인
gh run view <run_id> --log
```

### 초기 수집 완료 후

`batch-initial-collect.yml`의 schedule을 주석 처리하거나 삭제하여 비활성화:

```yaml
on:
  # schedule:
  #   - cron: '0 15 * * *'
  workflow_dispatch:  # 수동 실행은 유지
```

---

## 5. 데이터 흐름 전체 다이어그램

```
┌─────────────────────────────────────────────────────────────┐
│                    데이터 소스 (API)                          │
│  data.go.kr (거래/시설)  │  KOSIS (인구/범죄)  │  Kakao (지오코딩)  │
└───────────┬─────────────┴──────────────┬───────────────────┘
            │                            │
            ▼                            ▼
┌─────────────────────────────────────────────────────────────┐
│              GitHub Actions (배치 실행)                       │
│  batch-trade (12h) │ batch-quarterly │ batch-initial-collect │
└───────────┬─────────┴────────────────┴──────────────────────┘
            │
            ▼
┌─────────────────────────┐     sync_from_railway      ┌──────────────┐
│    Railway DB (마스터)    │ ─────────────────────────▶ │   로컬 DB     │
│  PostgreSQL 18.x        │     증분(수초)/전체(9분)     │  PostgreSQL   │
│  trade_history 253만    │                             │              │
│  rent_history 586만     │                             │              │
└───────────┬─────────────┘                             └──────────────┘
            │
            ▼
┌─────────────────────────┐
│    서비스 (Railway)       │
│  FastAPI + Cloudflare    │
│  지도/대시보드/챗봇       │
└─────────────────────────┘
```

---

## 6. 트러블슈팅

### 배치 실패 시

```bash
# GitHub Actions 로그 확인
gh run list --workflow=batch-initial-collect.yml --limit 3
gh run view <run_id> --log-failed

# 체크포인트 확인
.venv/bin/python -c "
from batch.db import get_connection
conn = get_connection()
cur = conn.cursor()
cur.execute(\"SELECT extra FROM common_code WHERE group_id = 'initial_collect_checkpoint'\")
print(cur.fetchone())
conn.close()
"
```

### 동기화 불일치 시

```bash
# 건수 비교
.venv/bin/python << 'EOF'
import os, psycopg2
from dotenv import load_dotenv
from pathlib import Path
load_dotenv(Path(".env"))
for label, key in [("로컬", "DATABASE_URL"), ("Railway", "RAILWAY_DATABASE_URL")]:
    conn = psycopg2.connect(os.getenv(key))
    cur = conn.cursor()
    for t in ["trade_history", "rent_history"]:
        cur.execute(f"SELECT COUNT(*) FROM {t}")
        print(f"{label} {t}: {cur.fetchone()[0]:,}")
    conn.close()
EOF

# 전체 재동기화
.venv/bin/python -m batch.sync_from_railway --mode full
```

### pg_dump 버전 불일치

```bash
# Railway PostgreSQL 버전 확인 후 맞는 클라이언트 설치
brew install postgresql@18
# 스크립트가 자동으로 /opt/homebrew/opt/postgresql@18/bin/pg_dump 사용
```
