"""배치 파이프라인 설정."""

import os
from pathlib import Path
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")

# DB
DATABASE_URL = os.getenv("DATABASE_URL")

# API Keys
DATA_GO_KR_API_KEY = os.getenv("DATA_GO_KR_API_KEY", "")
DATA_GO_KR_API_SECONDARY_KEY = os.getenv("DATA_GO_KR_API_SECONDARY_KEY", "")
DATA_GO_KR_API_THIRD_KEY = os.getenv("DATA_GO_KR_API_THIRD_KEY", "")
KAKAO_API_KEY = os.getenv("KAKAO_API_KEY", "")
KOSIS_API_KEY = os.getenv("KOSIS_API_KEY", "")
NEIS_API_KEY = os.getenv("NEIS_API_KEY", "")

# Rate limits (seconds)
DATA_GO_KR_RATE = 0.15
KAKAO_RATE = 0.1

# 거래 수집 호출 예산 (2026-08-17)
# 실패 콜 하나의 비용이 전체 런타임을 지배한다. 정상 응답은 약 1초인데, 이전 설정
# (timeout 30 × retries 3 + 백오프)은 실패 콜 하나에 92초를 썼다. 254 시군구 × 2콜
# = 508콜 중 33콜(6%)만 재시도를 소진해도 60분 벽을 넘겼다(8/17 실측).
DATA_GO_KR_TIMEOUT = 15  # 정상 1초의 15배 여유
DATA_GO_KR_RETRIES = 2  # 최악 콜 = 15 + 백오프 1 + 15 = 31초
DATA_GO_KR_RETRY_BACKOFF = 1.0  # 지수 백오프 기준 (1, 2, 4…)

# 수집 단계의 시간 상한. 초과하면 남은 시군구를 남기고 정상 반환한다 —
# 그래야 적재·점수 재계산 등 후속 단계가 실행되고 부분 수집분이 보존된다.
# 워크플로 timeout-minutes(60) = 수집 35 + 후속 약 7 + 여유.
COLLECT_BUDGET_MINUTES = 35

# 수집 대상에 항상 포함하는 직전 개월 수 (2026-10-19).
# 실거래 신고 기한이 계약 후 30일이라 지난달 하순 계약은 이번 달에 신고된다. 예전에는
# "DB 최신 계약월~이번 달"만 조회해 월초에 이번 달 거래가 1건이라도 들어오면 지난달이
# 빠졌다 — 2026-04 이후 계약 하순/상순 비율이 평시 1.0~1.5 → 0.4~0.75 로 떨어졌다.
# 1개월 = 회차당 호출 2배(약 518 → 1,036콜, 수집 17~20분)로 예산 35분 안에 든다.
COLLECT_LOOKBACK_MONTHS = 1

# 수집 중 DB 커넥션 유지 간격 (2026-10-20). 수집(외부 API, 15분+) 동안 커넥션은
# 트랜잭션을 연 채 유휴였고, TCP keepalive 만으로는 서버·프록시의 세션 정리를 못 막아
# 10/19 20:33 UTC 회차가 적재 직전 "SSL SYSCALL error: EOF detected" 로 0건 적재.
# 이 간격마다 SELECT 1 + commit 으로 세션을 활동 상태로 두고 열린 트랜잭션을 닫는다.
# 재연결이 아닌 이유: 거래 쓰기 잠금(세션 advisory lock)이 커넥션에 묶여 있다.
COLLECT_DB_HEARTBEAT_SECONDS = 60

# 실패율이 이 값을 넘으면 수집 요약에 경고를 남긴다 (예산 초과의 선행 지표).
COLLECT_FAILURE_WARN_RATIO = 0.05

# 연속 실패가 이 콜 수에 닿으면 연결 불가로 보고 수집을 접는다 (2026-10-12).
# 실측: 9/20~10/12 약 44회 중 10회가 ConnectTimeout 100% 로 예산 35분을 소진하고
# 0건 적재 — 실패는 늘 0% 아니면 100% 였다(회차별 러너 IP 차단 추정). 6콜 = 시군구 3곳
# × 매매·전월세, 최악 약 3분. 정상 회차의 산발 실패는 성공 콜이 끼면 리셋돼 걸리지 않는다.
COLLECT_ABORT_CONSECUTIVE_FAILURES = 6

# 지난달 정상 응답이 이 콜 수 이상인데 수집이 0건이면 API 원천 이상으로 보고 수집 단계를
# 실패로 올린다 (2026-11-30). 11/28 08시~11/30 07시(KST) 5회차가 호출 ~1,030건·실패 0·
# 수집 0건으로 '성공' 처리됐다 — 원천이 HTTP 200 으로 빈 결과를 돌려준 것으로 추정.
# 정상 0건(resultCode 000 + totalCount 0)과 호출 단위로는 구분되지 않아 월 단위로 본다.
# 이번 달은 월초에 전 지역 0건이 정상이라 판정에서 뺀다(지난달 이전만).
# 실측(2026-08~10): 지난달 매매·전월세 모두 0건 시군구 30~35곳(최대 70콜) / 259곳(518콜).
# 0건 지역이 회전 순서상 몰려도 넘지 않는 값으로, 한 달 호출 수보다는 충분히 작게 잡는다.
COLLECT_EMPTY_MONTH_MIN_CALLS = 100
KOSIS_RATE = 2.0
NEIS_RATE = 0.1

# 거래 데이터 API
TRADE_URL = (
    "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"
)
RENT_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent"

# 수도권 시도 코드 (서울 11, 경기 41, 인천 28)
METRO_SIDO_PREFIXES = ("11", "41", "28")

# KOSIS 시도 코드 (전국 17개 시도) — 인구 통계 수집용
KOSIS_SIDO_CODES = {
    "11": "서울특별시",
    "26": "부산광역시",
    "27": "대구광역시",
    "28": "인천광역시",
    "29": "광주광역시",
    "30": "대전광역시",
    "31": "울산광역시",
    "36": "세종특별자치시",
    "41": "경기도",
    "51": "강원특별자치도",  # KOSIS: 42 → 51 (특별자치도 전환)
    "43": "충청북도",
    "44": "충청남도",
    "52": "전북특별자치도",  # KOSIS: 45 → 52 (특별자치도 전환)
    "46": "전라남도",
    "47": "경상북도",
    "48": "경상남도",
    "50": "제주특별자치도",
}

# 병렬 처리
ENRICH_WORKERS = int(os.getenv("ENRICH_WORKERS", "5"))

# 정비사업 원본 새 버전 감지 (ADR-019 부기, batch/redevelopment/watch_sources.py)
# 원본은 수동 다운로드·적재다. 감시는 페이지의 최신 기준일만 읽어 DB 적재 기준일과 비교한다.
# watch_url = 버전을 읽는 주소, download_url = 알림에 넣을 사람이 받으러 갈 페이지.
REDEVELOPMENT_WATCH_SOURCES = {
    "seoul_oa22856": {
        "watch_url": "https://data.seoul.go.kr/dataList/OA-22856/F/1/datasetView.do",
        "download_url": "https://data.seoul.go.kr/dataList/OA-22856/F/1/datasetView.do",
    },
    "molit_15160169": {
        "watch_url": "https://www.data.go.kr/catalog/15160169/fileData.json",
        "download_url": "https://www.data.go.kr/data/15160169/fileData.do",
    },
}
REDEVELOPMENT_WATCH_TIMEOUT = 30
REDEVELOPMENT_WATCH_USER_AGENT = "Mozilla/5.0 (compatible; apt-recom-watch/1.0)"

# Slack Incoming Webhook (GitHub Actions 시크릿 SLACK_WEBHOOK_URL). 없으면 알림 단계가 실패한다.
SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "")
SLACK_TIMEOUT = 15
