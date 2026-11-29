"""PostgreSQL connection utility with table/index creation for apartment recommendation app.

Connection pool 정책
- 서버(FastAPI) 기동 시 `init_pool()` 로 `ThreadedConnectionPool` 을 1회 초기화.
- 종료 시 `close_pool()` 로 모두 정리.
- `DictConnection()` / `get_connection()` 은 pool 에서 raw conn 을 빌려오고 `close()` 시 반납.
- 배치·CLI(build_db 등 lifespan 미동작 경로)는 `get_connection(use_pool=False)` 로 pool 우회.
- raw psycopg2 conn 의 close 를 monkey-patch 하지 않고 `PooledConnection` wrapper 로 감싼다.
"""

import os
import threading
from pathlib import Path

import psycopg2
import psycopg2.errors
import psycopg2.extras
from psycopg2 import pool as psycopg2_pool
from dotenv import load_dotenv

# Load .env from project root
_env_path = Path(__file__).resolve().parent.parent.parent / ".env"
load_dotenv(_env_path)

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    f"postgresql://{os.getenv('USER', 'postgres')}@localhost:5432/apt_recom",
)

_POOL_MIN = int(os.getenv("DB_POOL_MIN", "1"))
_POOL_MAX = int(os.getenv("DB_POOL_MAX", "10"))
_pool: psycopg2_pool.ThreadedConnectionPool | None = None
_pool_lock = threading.Lock()


def init_pool() -> None:
    """프로세스 당 1회 pool 초기화 (lifespan startup). 멱등."""
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = psycopg2_pool.ThreadedConnectionPool(
                _POOL_MIN, _POOL_MAX, dsn=DATABASE_URL
            )
            print(f"[db] pool initialized (min={_POOL_MIN}, max={_POOL_MAX})")


def close_pool() -> None:
    """프로세스 종료 시 pool 전체 해제 (lifespan shutdown)."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.closeall()
            _pool = None
            print("[db] pool closed")


def _pool_acquire(autocommit: bool):
    """pool 에서 raw conn 을 빌려오고 autocommit 모드 세팅.

    pool 이 없으면 lazy init (개발 환경에서 lifespan 없이 DictConnection 쓰는 경우 대비).
    """
    if _pool is None:
        init_pool()
    assert _pool is not None  # init_pool 이후에는 반드시 생성됨
    raw = _pool.getconn()
    raw.autocommit = autocommit
    return raw


def _pool_release(raw) -> None:
    """raw conn 을 pool 로 반납. broken conn 은 close 로 폐기."""
    if _pool is None or raw is None:
        return
    try:
        # 미완결 트랜잭션은 pool 오염 방지를 위해 rollback
        if not raw.autocommit and raw.status != psycopg2.extensions.STATUS_READY:
            raw.rollback()
    except Exception:
        pass
    try:
        _pool.putconn(raw)
    except Exception:
        try:
            raw.close()
        except Exception:
            pass


class PooledConnection:
    """psycopg2 connection wrapper.

    raw conn 의 C 확장 메서드(close)를 monkey-patch 하지 않고, 외부에서 쓰는
    인터페이스(cursor/commit/rollback/close)만 명시 노출한다. 그 외 속성은
    `__getattr__` 로 raw 로 proxy.

    `pooled=True` 면 close() 가 pool 반납, `pooled=False` 면 raw.close() 호출.
    """

    def __init__(self, raw, pooled: bool):
        self._raw = raw
        self._pooled = pooled
        self._closed = False

    def cursor(self, *args, **kwargs):
        return self._raw.cursor(*args, **kwargs)

    def commit(self):
        return self._raw.commit()

    def rollback(self):
        return self._raw.rollback()

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._pooled:
            _pool_release(self._raw)
        else:
            try:
                self._raw.close()
            except Exception:
                pass

    def __getattr__(self, name):
        # autocommit, status, encoding 등 자주 쓰지 않는 속성 proxy
        return getattr(self._raw, name)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def get_connection(db_path=None, use_pool: bool = True):
    """트랜잭션 경로용 conn (autocommit=False).

    - `use_pool=True` (기본, 서버 런타임): pool 에서 빌림. close() 시 반납.
    - `use_pool=False` (batch/CLI/build_db): 직접 connect. close() 시 raw close.

    db_path 는 과거 sqlite 호환용 더미 인자 (무시됨).
    """
    if use_pool:
        raw = _pool_acquire(autocommit=False)
        return PooledConnection(raw, pooled=True)
    raw = psycopg2.connect(DATABASE_URL)
    raw.autocommit = False
    return PooledConnection(raw, pooled=False)


def get_dict_cursor(conn):
    """Return a cursor that returns rows as dicts."""
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


class DictConnection:
    """자동커밋 + RealDictCursor 반환 래퍼. pool 기반.

    기존 호출부 호환:
        conn = DictConnection()
        rows = conn.execute("SELECT ...", [param]).fetchall()
        conn.close()
    """

    def __init__(self):
        self._raw = _pool_acquire(autocommit=True)
        self._closed = False

    def execute(self, sql, params=None):
        cur = self._raw.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(sql, params or [])
        return cur

    def commit(self):
        # autocommit=True 이므로 no-op. 호환용 유지.
        pass

    def close(self):
        if self._closed:
            return
        self._closed = True
        _pool_release(self._raw)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def create_tables(conn) -> None:
    """Create all tables (without indexes)."""
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS apartments (
            pnu TEXT PRIMARY KEY,
            bld_nm TEXT,
            display_name TEXT,
            total_hhld_cnt INTEGER,
            dong_count INTEGER,
            max_floor INTEGER,
            use_apr_day TEXT,
            plat_plc TEXT,
            new_plat_plc TEXT,
            bjd_code TEXT,
            sigungu_code TEXT,
            lat DOUBLE PRECISION,
            lng DOUBLE PRECISION,
            group_pnu TEXT
        );

        CREATE TABLE IF NOT EXISTS facilities (
            facility_id TEXT PRIMARY KEY,
            facility_type TEXT,
            facility_subtype TEXT,
            name TEXT,
            lat DOUBLE PRECISION,
            lng DOUBLE PRECISION,
            address TEXT,
            is_active BOOLEAN DEFAULT TRUE,
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS apt_facility_summary (
            pnu TEXT,
            facility_subtype TEXT,
            nearest_distance_m DOUBLE PRECISION,
            count_1km INTEGER,
            count_3km INTEGER,
            count_5km INTEGER,
            PRIMARY KEY (pnu, facility_subtype)
        );

        CREATE TABLE IF NOT EXISTS trade_history (
            id SERIAL PRIMARY KEY,
            apt_seq TEXT,
            sgg_cd TEXT,
            apt_nm TEXT,
            deal_amount INTEGER,
            exclu_use_ar DOUBLE PRECISION,
            floor INTEGER,
            deal_year INTEGER,
            deal_month INTEGER,
            deal_day INTEGER,
            build_year INTEGER,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS rent_history (
            id SERIAL PRIMARY KEY,
            apt_seq TEXT,
            sgg_cd TEXT,
            apt_nm TEXT,
            deposit INTEGER,
            monthly_rent INTEGER,
            exclu_use_ar DOUBLE PRECISION,
            floor INTEGER,
            deal_year INTEGER,
            deal_month INTEGER,
            deal_day INTEGER,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS trade_apt_mapping (
            apt_seq TEXT PRIMARY KEY,
            pnu TEXT,
            apt_nm TEXT,
            sgg_cd TEXT,
            match_method TEXT
        );

        -- 물리 판정으로 해제한 매핑의 원본 보존 (ADR-017). 되돌릴 때 이 행을 다시 넣는다.
        -- 채우는 곳: scripts/rematch_bad_mappings.py --unmap-no-target
        CREATE TABLE IF NOT EXISTS trade_apt_mapping_removed (
            id SERIAL PRIMARY KEY,
            apt_seq TEXT NOT NULL,
            pnu TEXT,
            apt_nm TEXT,
            sgg_cd TEXT,
            match_method TEXT,
            reason TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (apt_seq, created_at)
        );

        CREATE TABLE IF NOT EXISTS school_zones (
            pnu TEXT PRIMARY KEY,
            elementary_school_name TEXT,
            elementary_school_id TEXT,
            elementary_school_full_name TEXT,
            elementary_zone_id TEXT,
            middle_school_zone TEXT,
            middle_school_zone_id TEXT,
            high_school_zone TEXT,
            high_school_zone_id TEXT,
            high_school_zone_type TEXT,
            edu_office_name TEXT,
            edu_district TEXT
        );

        CREATE TABLE IF NOT EXISTS apt_price_score (
            pnu TEXT PRIMARY KEY,
            price_per_m2 DOUBLE PRECISION,
            sgg_avg_price_per_m2 DOUBLE PRECISION,
            price_score DOUBLE PRECISION,
            jeonse_ratio DOUBLE PRECISION,
            -- 저평가 점수 (hedonic 잔차 전국 백분위, 0~100 높을수록 저평가).
            -- 보충: batch/ml/build_undervalue (trade 체인). 최근 2년 거래 없는
            -- 아파트는 NULL 유지 — 조립(facility_scores 4e)이 중립 50 처리.
            undervalue_score DOUBLE PRECISION
        );

        CREATE TABLE IF NOT EXISTS apt_safety_score (
            pnu TEXT PRIMARY KEY,
            safety_score DOUBLE PRECISION,
            cctv_count_500m INTEGER,
            cctv_count_1km INTEGER,
            nearest_cctv_m DOUBLE PRECISION,
            crime_safety_score DOUBLE PRECISION,
            micro_score DOUBLE PRECISION,
            access_score DOUBLE PRECISION,
            macro_score DOUBLE PRECISION,
            complex_score DOUBLE PRECISION,
            data_reliability DOUBLE PRECISION,
            crime_hotspot_grade DOUBLE PRECISION,
            score_version INTEGER DEFAULT 2,
            complex_cctv_score DOUBLE PRECISION,
            complex_security_score DOUBLE PRECISION,
            complex_mgr_score DOUBLE PRECISION,
            complex_parking_score DOUBLE PRECISION,
            regional_safety_score DOUBLE PRECISION,
            crime_adjust_score DOUBLE PRECISION,
            complex_data_source TEXT
        );

        CREATE TABLE IF NOT EXISTS traffic_accident_hotspot (
            id SERIAL PRIMARY KEY,
            sigungu_name TEXT,
            spot_name TEXT,
            accident_cnt INTEGER,
            casualty_cnt INTEGER,
            death_cnt INTEGER,
            serious_cnt INTEGER,
            lat DOUBLE PRECISION,
            lng DOUBLE PRECISION,
            bjd_code TEXT
        );

        CREATE TABLE IF NOT EXISTS apt_kapt_info (
            pnu TEXT PRIMARY KEY,
            kapt_code TEXT,
            kapt_name TEXT,
            sigungu_code TEXT,
            -- 기본 정보
            sale_type TEXT,
            heat_type TEXT,
            builder TEXT,
            developer TEXT,
            apt_type TEXT,
            mgr_type TEXT,
            hall_type TEXT,
            structure TEXT,
            -- 면적/규모
            total_area DOUBLE PRECISION,
            priv_area DOUBLE PRECISION,
            mgmt_area DOUBLE PRECISION,
            ho_cnt INTEGER,
            dong_cnt INTEGER,
            top_floor INTEGER,
            top_floor_official INTEGER,
            base_floor INTEGER,
            use_date TEXT,
            -- 세대 구성
            sale_ho_cnt INTEGER,
            rent_ho_cnt INTEGER,
            rent_public_cnt INTEGER,
            rent_private_cnt INTEGER,
            -- 면적 구간별 세대수
            area_under_60 INTEGER,
            area_60_85 INTEGER,
            area_85_135 INTEGER,
            area_over_135 INTEGER,
            -- 관리/경비
            mgmt_company TEXT,
            general_mgmt_type TEXT,
            general_mgmt_staff INTEGER,
            security_type TEXT,
            security_staff INTEGER,
            security_company TEXT,
            -- 주차
            parking_cnt INTEGER,
            parking_ground INTEGER,
            parking_underground INTEGER,
            -- 전기차
            total_car_cnt INTEGER,
            ev_car_cnt INTEGER,
            ev_charger_cnt INTEGER,
            ev_charger_ground INTEGER,
            ev_charger_underground INTEGER,
            ev_parking_ground INTEGER,
            ev_parking_underground INTEGER,
            -- 시설/설비
            cctv_cnt INTEGER,
            elevator_cnt INTEGER,
            elevator_passenger INTEGER,
            elevator_freight INTEGER,
            elevator_mixed INTEGER,
            elevator_disabled INTEGER,
            elevator_emergency INTEGER,
            home_network TEXT,
            welfare TEXT,
            convenience_facilities TEXT,
            -- 주소/연락처
            jibun_addr TEXT,
            road_addr TEXT,
            tel TEXT,
            fax TEXT,
            homepage TEXT,
            zipcode TEXT,
            -- API 보충 (Phase 2)
            subway_info TEXT,
            bus_time TEXT,
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );

        -- 전용/공급면적 정보 (호별 전유부 집계)
        CREATE TABLE IF NOT EXISTS apt_area_info (
            pnu TEXT PRIMARY KEY,
            min_area DOUBLE PRECISION,
            max_area DOUBLE PRECISION,
            avg_area DOUBLE PRECISION,
            min_supply_area DOUBLE PRECISION,   -- 공급면적 = 전용 + 주거공용
            max_supply_area DOUBLE PRECISION,
            avg_supply_area DOUBLE PRECISION,
            unit_count INTEGER,
            area_types INTEGER,
            cnt_under_40 INTEGER,
            cnt_40_60 INTEGER,
            cnt_60_85 INTEGER,
            cnt_85_115 INTEGER,
            cnt_115_135 INTEGER,
            cnt_over_135 INTEGER,
            source TEXT,               -- bld_expos / kapt_bucket / trade_fallback
            last_refreshed TIMESTAMPTZ
        );
        -- 기존 레거시 테이블에 누락 컬럼 추가
        ALTER TABLE apartments ADD COLUMN IF NOT EXISTS display_name TEXT;
        ALTER TABLE apt_area_info ADD COLUMN IF NOT EXISTS source TEXT;
        ALTER TABLE apt_area_info ADD COLUMN IF NOT EXISTS last_refreshed TIMESTAMPTZ;
        ALTER TABLE apt_area_info ADD COLUMN IF NOT EXISTS min_supply_area DOUBLE PRECISION;
        ALTER TABLE apt_area_info ADD COLUMN IF NOT EXISTS max_supply_area DOUBLE PRECISION;
        ALTER TABLE apt_area_info ADD COLUMN IF NOT EXISTS avg_supply_area DOUBLE PRECISION;
        -- ADR-015 거래 키 칼럼은 _ensure_trade_key_columns() 가 별도 트랜잭션에서 추가한다.

        -- apt_kapt_info 보충 컬럼 (K-APT 20260417 엑셀 재적재용)
        ALTER TABLE apt_kapt_info ADD COLUMN IF NOT EXISTS joined_date TEXT;
        ALTER TABLE apt_kapt_info ADD COLUMN IF NOT EXISTS food_waste_method TEXT;
        ALTER TABLE apt_kapt_info ADD COLUMN IF NOT EXISTS cleaning_staff INTEGER;
        ALTER TABLE apt_kapt_info ADD COLUMN IF NOT EXISTS elevator_mgr_type TEXT;

        -- 동반 레코드의 소속 단지 (ADR-014). 분양·임대 혼합 단지에서 실제 PNU 를 내주고
        -- KAPT_<단지코드> 더미로 옮겨진 레코드가 원래 단지의 PNU 를 가리킨다. 실제 PNU 에 붙은
        -- 레코드와 아직 매핑되지 않은 더미는 NULL. 채우는 주체: batch/kapt/companion_records.py
        -- (적재 Phase C 의 경합 교체, scripts/swap_kapt_sale_rental). 합산 세대수 계산의 조인 키.
        ALTER TABLE apt_kapt_info ADD COLUMN IF NOT EXISTS parent_pnu TEXT;
        CREATE INDEX IF NOT EXISTS idx_apt_kapt_info_parent_pnu
            ON apt_kapt_info (parent_pnu) WHERE parent_pnu IS NOT NULL;

        -- 주택형별 면적/세대수 (K-APT 면적 엑셀의 "주거전용면적(세부)" row)
        CREATE TABLE IF NOT EXISTS apt_area_type (
            pnu TEXT NOT NULL,
            exclusive_area DOUBLE PRECISION NOT NULL,
            unit_count INTEGER NOT NULL,
            mgmt_area_total DOUBLE PRECISION,
            priv_area_total DOUBLE PRECISION,
            last_refreshed TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (pnu, exclusive_area)
        );
        CREATE INDEX IF NOT EXISTS idx_apt_area_type_pnu ON apt_area_type(pnu);

        CREATE TABLE IF NOT EXISTS apt_mgmt_cost (
            pnu TEXT,
            year_month TEXT,
            common_cost BIGINT,
            individual_cost BIGINT,
            repair_fund BIGINT,
            total_cost BIGINT,
            cost_per_unit BIGINT,
            detail JSONB,
            PRIMARY KEY (pnu, year_month)
        );

        -- detail.py 의 시군구·월별 관리비 percentile 캐시.
        -- batch.compute_mgmt_cost_stats 가 일배치로 갱신.
        -- detail 핸들러는 매 호출마다 percentile_cont 재계산하지 않고 이 테이블만 lookup.
        CREATE TABLE IF NOT EXISTS sigungu_mgmt_cost_stats (
            sigungu_code TEXT NOT NULL,
            year_month TEXT NOT NULL,
            median_per_unit DOUBLE PRECISION,
            median_per_m2 DOUBLE PRECISION,
            sample_size INTEGER NOT NULL DEFAULT 0,
            computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (sigungu_code, year_month)
        );

        CREATE TABLE IF NOT EXISTS population_by_district (
            sigungu_code TEXT,
            sigungu_name TEXT,
            sido_name TEXT,
            age_group TEXT,
            total_pop INTEGER,
            male_pop INTEGER,
            female_pop INTEGER,
            daytime_pop INTEGER,
            PRIMARY KEY (sigungu_code, age_group)
        );

        CREATE TABLE IF NOT EXISTS sigungu_safety_index (
            sigungu_code TEXT PRIMARY KEY,
            sido_name TEXT,
            sigungu_name TEXT,
            traffic_grade INTEGER,
            fire_grade INTEGER,
            crime_grade INTEGER,
            living_safety_grade INTEGER,
            suicide_grade INTEGER,
            infection_grade INTEGER,
            composite_score DOUBLE PRECISION
        );

        CREATE TABLE IF NOT EXISTS sigungu_crime_detail (
            sigungu_code TEXT PRIMARY KEY,
            murder INTEGER,
            robbery INTEGER,
            sexual_assault INTEGER,
            theft INTEGER,
            violence INTEGER,
            total_crime INTEGER,
            resident_pop INTEGER,
            effective_pop INTEGER,
            crime_rate DOUBLE PRECISION,
            crime_safety_score DOUBLE PRECISION,
            float_pop_ratio DOUBLE PRECISION,
            updated_year INTEGER
        );

        -- sigungu_crime_score(77행 구 테이블)는 sigungu_crime_detail 로 일원화되어
        -- 스키마에서 제거 (2026-07-04). 기존 DB 의 테이블 DROP 은 수동 정리 항목.

        -- 건축물대장 표제부 집계 (라이프점수 Phase 2-1: 승강기/주차)
        -- 수집: batch/annual/collect_building_register.py (동별 표제부 → 단지 합산)
        -- NULL 보충 전략: 미수집 pnu 는 nudge.py 4e 결측 중립화(50점)로 처리,
        -- 연 1회 재수집(--type building_register)으로 채움.
        CREATE TABLE IF NOT EXISTS apt_building_register (
            pnu TEXT PRIMARY KEY,
            elevator_count INTEGER,
            parking_total_count INTEGER,
            parking_indoor_count INTEGER,
            register_hhld_cnt INTEGER,
            register_dong_cnt INTEGER,
            parking_per_hhld DOUBLE PRECISION,
            -- 주거용 동의 사용승인일 범위(YYYYMMDD). 원천(getBrTitleInfo)이 이미
            -- 내려주는 값이라 추가 호출이 없다. apartments.use_apr_day 가 비어
            -- 있는 단지(2026-08-24 실측 973건)를 보충하는 데 쓴다.
            -- min/max 를 함께 두는 이유: 편차가 크면 단계별 준공이거나 한 PNU 에
            -- 여러 단지가 얹힌 것이라, 보충 시 그대로 쓰면 안 된다는 신호가 된다
            -- (같은 원인으로 세대수도 어긋난다 — '비산삼성래미안 160동' DB 92 / 대장 3,806).
            register_use_apr_day TEXT,
            register_use_apr_day_max TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );
        -- 위 두 컬럼은 2026-08-24 추가분이다. CREATE TABLE IF NOT EXISTS 는 이미
        -- 존재하는 DB 에 컬럼을 더하지 않으므로 ALTER 가 함께 있어야 한다 —
        -- collect_building_register 의 UPSERT 가 두 컬럼을 즉시 참조해서,
        -- 없으면 다음 배치가 'column does not exist' 로 전면 실패한다.
        -- **CREATE 뒤에 둔다**: ADD COLUMN IF NOT EXISTS 는 컬럼만 보호하고
        -- ALTER TABLE IF EXISTS 는 없어서, 빈 DB 에서 CREATE 보다 앞서면
        -- 'relation does not exist' 로 이 execute 배치 전체가 중단된다.
        ALTER TABLE apt_building_register
            ADD COLUMN IF NOT EXISTS register_use_apr_day TEXT;
        ALTER TABLE apt_building_register
            ADD COLUMN IF NOT EXISTS register_use_apr_day_max TEXT;

        -- 에어코리아 대기질 (라이프점수 Phase 2-4: score_air pseudo-subtype)
        -- 수집: batch/quarterly/collect_air_quality.py (측정소 + 월평균 누적 → apt 점수)
        -- 통계 API 보유 윈도우가 최근 ~4개월뿐이라 quarterly 마다 월평균을 upsert
        -- 누적하며, score_air 는 보유 구간 평균의 백분위(역방향)로 계산한다.
        CREATE TABLE IF NOT EXISTS air_quality_station (
            station_name TEXT PRIMARY KEY,           -- API msrstnName (자연키, 원본 키 보존)
            addr TEXT,
            lat DOUBLE PRECISION NOT NULL,           -- API dmX (명명 반전 주의)
            lng DOUBLE PRECISION NOT NULL,           -- API dmY
            mang_name TEXT,                          -- 측정망 구분 (도시대기/도로변대기/...)
            measured_items TEXT,                     -- API item 원문 (PM2.5 미측정소 식별용)
            is_active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS air_quality_monthly (
            id SERIAL PRIMARY KEY,
            station_name TEXT NOT NULL,
            measure_month CHAR(7) NOT NULL,          -- API msurMm 'YYYY-MM' 원형
            pm25 DOUBLE PRECISION,                   -- 결측 NULL (0 강제 금지)
            pm10 DOUBLE PRECISION,
            o3 DOUBLE PRECISION,
            no2 DOUBLE PRECISION,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE (station_name, measure_month)
        );
        CREATE INDEX IF NOT EXISTS idx_air_monthly_station ON air_quality_monthly (station_name);

        CREATE TABLE IF NOT EXISTS apt_air_score (
            -- pnu TEXT (apt_safety_score/apt_building_register 관례 준용) —
            -- apartments.pnu 는 TEXT 이며 정식 PNU(19자리) 외에 합성 키
            -- ('TRADE_...', 최대 45자)도 존재해 VARCHAR(19)로는 저장이
            -- 불가능하다(2026-07-07 실측: StringDataRightTruncation).
            pnu TEXT PRIMARY KEY,
            station_name TEXT,
            station_distance_m DOUBLE PRECISION,
            avg_pm25 DOUBLE PRECISION,               -- 보유 월평균 단순 평균
            month_count INTEGER,                     -- 평균에 쓰인 월 수 (윈도우 성숙도)
            score_air DOUBLE PRECISION,              -- (1 - pctrank(avg_pm25)) * 100
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS apt_vectors (
            pnu TEXT PRIMARY KEY,
            vector DOUBLE PRECISION[] NOT NULL,
            feature_names TEXT DEFAULT '',
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS common_code (
            group_id TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            extra TEXT DEFAULT '',
            sort_order INTEGER DEFAULT 0,
            PRIMARY KEY (group_id, code)
        );

        CREATE TABLE IF NOT EXISTS chat_feedback (
            id SERIAL PRIMARY KEY,
            user_message TEXT NOT NULL,
            assistant_message TEXT NOT NULL,
            tool_calls TEXT DEFAULT '[]',
            rating INTEGER NOT NULL,
            tags TEXT[] DEFAULT '{}',
            comment TEXT DEFAULT '',
            session_id TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );

        -- 사용자 행동 로그 (익명 device_id 기반, 90일 보관)
        CREATE TABLE IF NOT EXISTS user_event (
            id BIGSERIAL PRIMARY KEY,
            device_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            event_name TEXT,
            payload JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );

        -- 챗봇 대화 로그 (평가 여부 무관, 90일 보관)
        CREATE TABLE IF NOT EXISTS chat_log (
            id BIGSERIAL PRIMARY KEY,
            device_id TEXT,
            session_id TEXT,
            user_message TEXT NOT NULL,
            assistant_message TEXT NOT NULL,
            tool_calls JSONB DEFAULT '[]'::JSONB,
            context JSONB,
            terminated_early BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );

        -- MCP (Model Context Protocol) 호출 로그
        -- Claude Desktop / Cursor 등 외부 MCP 클라이언트의 tool 호출 1건당 1행.
        -- client_ip 는 X-Forwarded-For 첫 IP 의 /24 마스킹(예: '203.0.113.0/24').
        -- 사용자 분석은 (client_kind, client_ip, created_at) 기준으로 수행한다.
        CREATE TABLE IF NOT EXISTS mcp_call_log (
            id BIGSERIAL PRIMARY KEY,
            tool_name TEXT NOT NULL,
            arguments JSONB,
            client_ip TEXT,
            user_agent TEXT,
            client_kind TEXT,
            duration_ms INTEGER,
            success BOOLEAN NOT NULL DEFAULT TRUE,
            error_message TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        -- 대시보드 월별 집계 (trend 엔드포인트 전용)
        -- scope: 'ALL' 또는 sgg_cd 5자리. 최근 60개월 보관.
        CREATE TABLE IF NOT EXISTS dashboard_monthly_stats (
            scope TEXT NOT NULL,
            deal_year INTEGER NOT NULL,
            deal_month INTEGER NOT NULL,
            trade_volume INTEGER NOT NULL DEFAULT 0,
            trade_avg_price DOUBLE PRECISION NOT NULL DEFAULT 0,
            trade_avg_price_m2 DOUBLE PRECISION NOT NULL DEFAULT 0,
            trade_median_price_m2 DOUBLE PRECISION NOT NULL DEFAULT 0,
            rent_volume INTEGER NOT NULL DEFAULT 0,
            rent_avg_deposit DOUBLE PRECISION NOT NULL DEFAULT 0,
            rent_median_deposit_m2 DOUBLE PRECISION NOT NULL DEFAULT 0,
            refreshed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (scope, deal_year, deal_month)
        );

        -- 대시보드 30일 슬라이딩 윈도우 집계 (summary 엔드포인트 전용)
        -- 배치 실행 시점 기준 30~60일 전 윈도우(current)와 전년 동기(prev_year)를 저장.
        -- 매일 배치가 돌면 period_start/period_end가 하루씩 이동한다.
        CREATE TABLE IF NOT EXISTS dashboard_window_stats (
            scope TEXT NOT NULL,
            window_kind TEXT NOT NULL,
            period_start DATE NOT NULL,
            period_end DATE NOT NULL,
            trade_volume INTEGER NOT NULL DEFAULT 0,
            trade_median_price_m2 DOUBLE PRECISION NOT NULL DEFAULT 0,
            rent_volume INTEGER NOT NULL DEFAULT 0,
            rent_median_deposit_m2 DOUBLE PRECISION NOT NULL DEFAULT 0,
            refreshed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (scope, window_kind)
        );

        -- 대시보드 최근 3개월 시군구 랭킹 (ranking 엔드포인트 전용)
        -- API는 현재월만 반환. 3개월 보관은 월 경계 배치 타이밍 대비.
        CREATE TABLE IF NOT EXISTS dashboard_ranking_stats (
            type TEXT NOT NULL,
            deal_year INTEGER NOT NULL,
            deal_month INTEGER NOT NULL,
            sgg_cd TEXT NOT NULL,
            volume INTEGER NOT NULL,
            avg_value DOUBLE PRECISION NOT NULL DEFAULT 0,
            refreshed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (type, deal_year, deal_month, sgg_cd)
        );

        -- 오르는 단지: 단지×면적대 월별 중위 거래가 60개월 시계열 (상세 차트용)
        -- batch/trade/refresh_band_trend.py 가 기준월 기준 전체 재생성(DELETE+INSERT, 한 트랜잭션).
        CREATE TABLE IF NOT EXISTS apt_band_monthly_price (
            pnu TEXT NOT NULL,
            area_band TEXT NOT NULL,
            deal_ym INTEGER NOT NULL,
            median_price INTEGER NOT NULL,
            trade_count INTEGER NOT NULL,
            refreshed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (pnu, area_band, deal_ym)
        );

        -- 오르는 단지: 단지×면적대 스냅샷 (목록용, 기준월 1개)
        -- refresh_band_trend.py 가 전체 재생성. 대형 면적대는 한 단지가 여러 구간에 걸쳐 행이 나뉜다.
        -- NULL 허용 칼럼(change_*, relative_*, complex_*)은 표본 부족 시 배치가 NULL 로 둔다.
        CREATE TABLE IF NOT EXISTS apt_band_trend (
            pnu TEXT NOT NULL,
            area_band TEXT NOT NULL,
            sigungu_code TEXT NOT NULL,
            base_ym INTEGER NOT NULL,
            median_price_3m INTEGER,
            trade_count_3m INTEGER,
            trade_count_6m INTEGER,
            change_6m_pct DOUBLE PRECISION,
            change_12m_pct DOUBLE PRECISION,
            matched_type_count_6m INTEGER,
            matched_type_count_12m INTEGER,
            relative_change_6m_pct DOUBLE PRECISION,
            complex_grade TEXT,
            complex_rank INTEGER,
            complex_rank_total INTEGER,
            grade_window_months INTEGER,
            avg_floor_3m DOUBLE PRECISION,
            avg_floor_past_6m DOUBLE PRECISION,
            caution_codes TEXT[] NOT NULL DEFAULT '{}',
            refreshed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (pnu, area_band)
        );
        -- 주의 표시(2026-11-28 추가). 기존 테이블 보강 — 배치가 매번 전체 재생성하므로 기존 행은
        -- 다음 배치까지 빈 배열·NULL 로 남는다(화면은 배지 없음으로 표시).
        -- avg_floor_*: 최근 3개월 / 6개월 전 3개월 창의 지상층 평균(층 정보 없으면 NULL)
        -- caution_codes: common_code rising_caution 코드 배열
        ALTER TABLE apt_band_trend ADD COLUMN IF NOT EXISTS avg_floor_3m DOUBLE PRECISION;
        ALTER TABLE apt_band_trend ADD COLUMN IF NOT EXISTS avg_floor_past_6m DOUBLE PRECISION;
        ALTER TABLE apt_band_trend ADD COLUMN IF NOT EXISTS caution_codes TEXT[] NOT NULL DEFAULT '{}';
        CREATE INDEX IF NOT EXISTS idx_apt_band_trend_band_price
            ON apt_band_trend(area_band, median_price_3m);
        CREATE INDEX IF NOT EXISTS idx_apt_band_trend_band_sigungu
            ON apt_band_trend(area_band, sigungu_code);

        -- 오르는 단지: 시군구×면적대 스냅샷 (refresh_band_trend.py 가 전체 재생성)
        CREATE TABLE IF NOT EXISTS region_band_trend (
            sigungu_code TEXT NOT NULL,
            area_band TEXT NOT NULL,
            base_ym INTEGER NOT NULL,
            median_price_3m INTEGER,
            trade_count_3m INTEGER,
            change_6m_pct DOUBLE PRECISION,
            change_12m_pct DOUBLE PRECISION,
            region_grade TEXT,
            region_rank INTEGER,
            region_rank_total INTEGER,
            refreshed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (sigungu_code, area_band)
        );

        -- 오르는 단지: 거래 혼입 의심으로 집계에서 제외한 거래 키
        -- refresh_band_trend.py 가 제외 판정 때마다 갱신. reason: mapping_violation | build_year_mismatch
        CREATE TABLE IF NOT EXISTS apt_band_trend_excluded_key (
            apt_seq TEXT PRIMARY KEY,
            pnu TEXT,
            reason TEXT NOT NULL,
            refreshed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        -- 오르는 단지 코드값 (재실행 안전: 이미 있으면 유지)
        -- rising_area_band.extra = "하한,상한"(㎡, 빈 상한은 무한)
        INSERT INTO common_code (group_id, code, name, extra, sort_order) VALUES
            ('rising_area_band', '59', '59㎡급', '50,70', 1),
            ('rising_area_band', '84', '84㎡급', '70,100', 2),
            ('rising_area_band', '100', '대형 100–125㎡', '100,125', 3),
            ('rising_area_band', '125', '대형 125–150㎡', '125,150', 4),
            ('rising_area_band', '150', '대형 150–175㎡', '150,175', 5),
            ('rising_area_band', '175', '대형 175㎡ 이상', '175,', 6),
            ('rising_region_grade', 'S+', 'S+', '', 1),
            ('rising_region_grade', 'S', 'S', '', 2),
            ('rising_region_grade', 'S-', 'S-', '', 3),
            ('rising_region_grade', 'A+', 'A+', '', 4),
            ('rising_region_grade', 'A', 'A', '', 5),
            ('rising_region_grade', 'A-', 'A-', '', 6),
            ('rising_region_grade', 'B+', 'B+', '', 7),
            ('rising_region_grade', 'B', 'B', '', 8),
            ('rising_region_grade', 'B-', 'B-', '', 9),
            ('rising_region_grade', 'C+', 'C+', '', 10),
            ('rising_region_grade', 'C', 'C', '', 11),
            ('rising_region_grade', 'C-', 'C-', '', 12),
            ('rising_region_grade', 'D+', 'D+', '', 13),
            ('rising_region_grade', 'D', 'D', '', 14),
            ('rising_region_grade', 'D-', 'D-', '', 15),
            ('rising_complex_grade', 'S', 'S', '', 1),
            ('rising_complex_grade', 'A', 'A', '', 2),
            ('rising_complex_grade', 'B', 'B', '', 3),
            ('rising_complex_grade', 'C', 'C', '', 4),
            ('rising_complex_grade', 'D', 'D', '', 5),
            ('rising_scope_sido', '11', '서울', '', 1),
            ('rising_scope_sido', '28', '인천', '', 2),
            ('rising_scope_sido', '41', '경기', '', 3),
            -- 주의 표시: name = 배지 문구, extra = 툴팁 설명. 판정 기준은 batch/trade/band_trend_calc.py
            ('rising_caution', 'low_sample', '표본 적음',
             '거래가 적어 변화율이 크게 흔들릴 수 있어요', 1),
            ('rising_caution', 'floor_mix_up', '고층 거래 위주',
             '최근 거래가 이전보다 높은 층에 몰려 상승률이 실제보다 커 보일 수 있어요', 2),
            -- 상승과 함께 보이는 정보: name = 제목, extra = 설명. 판정 기준은 services/rising_signals.py
            ('rising_signal', 'region_wide', '지역 흐름과 함께 오름',
             '같은 지역·같은 면적대 단지들도 함께 올랐어요', 1),
            ('rising_signal', 'outpacing_region', '지역보다 더 오름',
             '같은 지역·같은 면적대 평균보다 더 많이 올랐어요', 2),
            ('rising_signal', 'rebuild_age', '재건축 연식',
             '재건축 기대가 가격에 반영되기도 하는 연식이에요', 3),
            ('rising_signal', 'near_subway', '역 가까움',
             '지하철역까지 걸어서 가기 좋은 거리예요', 4)
        ON CONFLICT (group_id, code) DO NOTHING;

        -- 정비사업 구역 (ADR-019). batch/redevelopment/load_redevelopment.py 가 원본 파일(서울 OA-22856 분기,
        -- 국토부 15160169 연간)을 출처별 스냅샷으로 적재한다. 비즈니스 키 = (source, source_zone_key).
        -- 단계별 일자·기존 가구수는 서울 출처만 채운다(국토부 원본에 없음 — 보충 프로세스 없음, NULL 유지).
        CREATE TABLE IF NOT EXISTS redevelopment_zone (
            id SERIAL PRIMARY KEY,
            source TEXT NOT NULL,
            source_zone_key TEXT NOT NULL,
            sigungu_code TEXT NOT NULL,
            zone_name TEXT NOT NULL,
            business_type_code TEXT NOT NULL,
            business_type_raw TEXT NOT NULL,
            stage_code TEXT NOT NULL,
            stage_raw TEXT NOT NULL,
            jibun_address TEXT,
            road_address TEXT,
            zone_designated_on DATE,
            committee_on DATE,
            association_approved_on DATE,
            building_review_on DATE,
            project_approved_on DATE,
            management_disposal_on DATE,
            relocation_started_on DATE,
            construction_started_on DATE,
            count_existing_households INTEGER,
            count_planned_households INTEGER,
            source_base_date DATE NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (source, source_zone_key)
        );
        CREATE INDEX IF NOT EXISTS idx_redevelopment_zone_sigungu
            ON redevelopment_zone(sigungu_code, business_type_code);

        -- 정비구역 ↔ 단지(대표 PNU) 다대다. match_method: jibun_exact | jibun_main | name | manual.
        -- manual 은 재적재해도 유지된다. apartments 는 정리 배치(purge_dead_apartments)가 지우므로 FK 대신 인덱스.
        CREATE TABLE IF NOT EXISTS redevelopment_zone_apartment (
            zone_id INTEGER NOT NULL REFERENCES redevelopment_zone(id) ON DELETE CASCADE,
            pnu TEXT NOT NULL,
            match_method TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (zone_id, pnu)
        );
        CREATE INDEX IF NOT EXISTS idx_redevelopment_zone_apartment_pnu
            ON redevelopment_zone_apartment(pnu);

        -- 정비사업 코드값. extra = 원본 표기 별칭('|' 구분) — 출처마다 표기가 달라 코드로 접는다.
        -- redevelopment_source.extra = 이 출처를 쓰는 시도 코드(',' 구분). 서울은 분기·주소가 있는 서울시 출처만 쓴다.
        INSERT INTO common_code (group_id, code, name, extra, sort_order) VALUES
            ('redevelopment_source', 'seoul_oa22856', '서울시 도시정비사업 통계(OA-22856)', '11', 1),
            ('redevelopment_source', 'molit_15160169', '국토교통부 전국 도시정비사업 통합 데이터(15160169)', '28,41', 2),
            ('redevelopment_stage', 'zone_designated', '구역지정', '구역지정|2)정비구역지정', 1),
            ('redevelopment_stage', 'committee', '추진위원회', '추진위|3)추진위구성', 2),
            ('redevelopment_stage', 'association', '조합설립', '조합설립|4)조합설립인가|17)사업시행자지정', 3),
            ('redevelopment_stage', 'building_review', '건축심의', '건축심의', 4),
            ('redevelopment_stage', 'project_approval', '사업시행인가', '사업시행|5)사업시행인가', 5),
            ('redevelopment_stage', 'management_disposal', '관리처분인가', '관리처분|6)관리처분인가', 6),
            ('redevelopment_stage', 'construction', '착공', '착공|7)착공', 7),
            ('redevelopment_business_type', 'rebuild_apartment', '공동주택 재건축',
             '공동주택재건축|아파트지구재건축|3)재건축(공동주택)', 1),
            ('redevelopment_business_type', 'rebuild_house', '단독주택 재건축',
             '단독주택재건축|4)재건축(단독주택)', 2),
            ('redevelopment_business_type', 'redevelop_housing', '주택정비형 재개발',
             '주택정비형 재개발|1)재개발(주택정비)', 3),
            ('redevelopment_business_type', 'redevelop_urban', '도시정비형 재개발',
             '도시정비형 재개발|2)재개발(도시정비)', 4),
            ('redevelopment_business_type', 'residential_improvement', '주거환경개선',
             '5)주거환경개선', 5)
        ON CONFLICT (group_id, code) DO NOTHING;

        -- 국토부 실거래 API 조회 코드 (ADR-013 부기, 2026-11-26 실측).
        -- 인천 개편 후 API 는 구코드(28110·28140·28260) 조회에 0건을 주고 과거 월까지
        -- 신코드로 응답한다. code = 내부 구코드, name = 쉼표 구분 API 조회 코드.
        -- 사용: batch/region_codes.api_query_codes (collect_trades, backfill_dealing_gbn)
        INSERT INTO common_code (group_id, code, name, extra, sort_order) VALUES
            ('trade_api_query_code', '28110', '28125,28155', '인천 중구 → 제물포구(일부)·영종구', 1),
            ('trade_api_query_code', '28140', '28125', '인천 동구 → 제물포구(일부)', 2),
            ('trade_api_query_code', '28260', '28275,28290', '인천 서구 → 서해구·검단구', 3)
        ON CONFLICT (group_id, code) DO NOTHING;

        -- apartments.display_name 자동 보완 트리거
        -- 다양한 INSERT 사이트(enrich_apartments, backfill_trades 등)에서 display_name을
        -- 명시하지 않았을 때 K-APT 명칭(bld_nm)으로 자동 채움. UPDATE에는 적용하지 않아
        -- 운영자/배치의 명시적 display_name 갱신을 보호한다.
        CREATE OR REPLACE FUNCTION apartments_fill_display_name()
        RETURNS TRIGGER AS $$
        BEGIN
            IF NEW.display_name IS NULL OR NEW.display_name = '' THEN
                NEW.display_name := NEW.bld_nm;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;

        DROP TRIGGER IF EXISTS apartments_display_name_default ON apartments;
        CREATE TRIGGER apartments_display_name_default
        BEFORE INSERT ON apartments
        FOR EACH ROW
        EXECUTE FUNCTION apartments_fill_display_name();
    """)
    conn.commit()
    _ensure_trade_key_columns(conn)
    print("Tables created.")


# ADR-015 거래 키 전환 칼럼 (테이블, 칼럼, 타입). 타입은 로컬 DB 실측과 같게 맞췄다
# (api_apt_seq VARCHAR(30), dealing_gbn VARCHAR(20) 은 적재 코드가 이미 쓰던 칼럼의 선언 누락분).
_TRADE_KEY_COLUMNS = (
    ("trade_history", "legacy_apt_seq", "TEXT"),
    ("trade_history", "apt_seq_method", "TEXT"),
    ("trade_history", "api_apt_seq", "VARCHAR(30)"),
    ("trade_history", "dealing_gbn", "VARCHAR(20)"),
    ("rent_history", "legacy_apt_seq", "TEXT"),
    ("rent_history", "apt_seq_method", "TEXT"),
    ("rent_history", "api_apt_seq", "VARCHAR(30)"),
    ("rent_history", "build_year", "INTEGER"),
)
_DDL_LOCK_TIMEOUT = "5s"


def _ensure_trade_key_columns(conn) -> None:
    """거래 테이블(수백만 행) 칼럼을 없을 때만 추가한다 — 기동 DDL 잠금 대기 방지.

    `ADD COLUMN IF NOT EXISTS` 도 칼럼이 있든 없든 ACCESS EXCLUSIVE 잠금을 먼저 요청한다.
    거래 배치·키 변경이 테이블을 쓰는 중이면 기동이 그 뒤에 줄 서고, 이어지는 모든 조회가
    다시 그 뒤에 줄 선다. 그래서 information_schema 로 없는 칼럼만 ALTER 하고, 잠금 대기는
    lock_timeout 으로 자른다. SET LOCAL 이 create_tables 본문에 번지지 않도록 별도
    트랜잭션으로 실행한다. 시간 초과 시 이 트랜잭션만 롤백하고 경고 후 계속한다(다음 기동에 재시도).

    분기 안의 ALTER 에도 IF NOT EXISTS 를 둔다 — 서버 프로세스 여러 개가 동시에 기동하면 둘 다
    "없음"을 확인한 뒤 ALTER 하므로, 늦은 쪽이 "already exists" 로 기동 마이그레이션 전체를
    롤백했다(2026-10-14 배포, workers 2개). 잠금을 잡은 뒤 다시 확인하는 IF NOT EXISTS 가 경쟁을 흡수한다.
    """
    specs = ",\n".join(f"('{t}', '{c}', '{ty}')" for t, c, ty in _TRADE_KEY_COLUMNS)
    cur = conn.cursor()
    try:
        cur.execute(f"""
            SET LOCAL lock_timeout = '{_DDL_LOCK_TIMEOUT}';
            DO $$
            DECLARE
                spec RECORD;
            BEGIN
                FOR spec IN SELECT * FROM (VALUES {specs}) AS v(tbl, col, typ) LOOP
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_schema = current_schema()
                          AND table_name = spec.tbl AND column_name = spec.col
                    ) THEN
                        EXECUTE format('ALTER TABLE %I ADD COLUMN IF NOT EXISTS %I %s', spec.tbl, spec.col, spec.typ);
                    END IF;
                END LOOP;
            END $$;
        """)
        conn.commit()
    except psycopg2.errors.LockNotAvailable as e:
        conn.rollback()
        print(f"[schema] ADR-015 거래 키 칼럼 추가 보류 — 잠금 대기 {_DDL_LOCK_TIMEOUT} 초과: {e}")


def ensure_logging_indexes(conn) -> None:
    """사용자 행동 로그·챗 로그·MCP 호출 로그 테이블의 인덱스를 보장.

    server startup 에서 호출되어 user_event / chat_log / mcp_call_log 테이블에
    필요한 인덱스가 항상 존재하도록 한다. IF NOT EXISTS 로 멱등.
    """
    cur = conn.cursor()
    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_user_event_device_created ON user_event(device_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_user_event_type_created ON user_event(event_type, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_user_event_created_brin ON user_event USING brin(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_user_event_payload_gin ON user_event USING gin(payload jsonb_path_ops)",
        "CREATE INDEX IF NOT EXISTS idx_chat_log_device_created ON chat_log(device_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_chat_log_created_brin ON chat_log USING brin(created_at)",
        # MCP 호출 로그 — 일별 BRIN 회전 + (kind, ip, day) 사용자 카운트 + tool 별 집계 + arguments 분석
        "CREATE INDEX IF NOT EXISTS idx_mcp_call_log_created_brin ON mcp_call_log USING brin(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_mcp_call_log_kind_created ON mcp_call_log(client_kind, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_mcp_call_log_tool_created ON mcp_call_log(tool_name, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_mcp_call_log_ip_created ON mcp_call_log(client_ip, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_mcp_call_log_args_gin ON mcp_call_log USING gin(arguments jsonb_path_ops)",
    ]
    for sql in indexes:
        cur.execute(sql)
    conn.commit()


def ensure_dashboard_indexes(conn) -> None:
    """대시보드 집계 테이블 보조 인덱스를 보장.

    startup 에서 호출되어 dashboard_* 집계 테이블의 보조 인덱스가 항상
    존재하도록 한다. 행 수가 작아(수천) 부담 없음. IF NOT EXISTS 로 멱등.
    원천 테이블(trade/rent_history) 인덱스는 create_indexes() 쪽에서 관리.
    """
    cur = conn.cursor()
    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_dash_ranking_lookup ON dashboard_ranking_stats(type, deal_year DESC, deal_month DESC, volume DESC)",
    ]
    for sql in indexes:
        cur.execute(sql)
    conn.commit()


def create_indexes(conn) -> None:
    """Create indexes after all data is loaded."""
    cur = conn.cursor()
    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_summary_pnu ON apt_facility_summary(pnu)",
        "CREATE INDEX IF NOT EXISTS idx_trade_sgg ON trade_history(sgg_cd)",
        "CREATE INDEX IF NOT EXISTS idx_trade_seq ON trade_history(apt_seq)",
        # idx_trade_year(deal_year) 제거 — 운영 0 scans, idx_trade_ymd(deal_year, ...) 가 커버.
        "CREATE INDEX IF NOT EXISTS idx_rent_sgg ON rent_history(sgg_cd)",
        "CREATE INDEX IF NOT EXISTS idx_rent_seq ON rent_history(apt_seq)",
        "CREATE INDEX IF NOT EXISTS idx_apt_sigungu ON apartments(sigungu_code)",
        "CREATE INDEX IF NOT EXISTS idx_apt_bjd ON apartments(bjd_code)",
        "CREATE INDEX IF NOT EXISTS idx_trade_map_pnu ON trade_apt_mapping(pnu)",
        "CREATE INDEX IF NOT EXISTS idx_apt_group_pnu ON apartments(group_pnu)",
        "CREATE INDEX IF NOT EXISTS idx_feedback_rating ON chat_feedback(rating)",
        "CREATE INDEX IF NOT EXISTS idx_feedback_created ON chat_feedback(created_at)",
        # 대시보드 성능용 복합 인덱스
        "CREATE INDEX IF NOT EXISTS idx_trade_ymd ON trade_history(deal_year, deal_month, deal_day)",
        "CREATE INDEX IF NOT EXISTS idx_rent_ymd ON rent_history(deal_year, deal_month, deal_day)",
        # idx_trade_sgg_date(sgg_cd, deal_year, deal_month) 제거 — 운영 0 scans,
        # idx_trade_sgg_recent(sgg_cd, deal_year DESC, ...) 가 동일 prefix 를 커버.
        "CREATE INDEX IF NOT EXISTS idx_rent_sgg_date ON rent_history(sgg_cd, deal_year, deal_month)",
        "CREATE INDEX IF NOT EXISTS idx_trade_apt_sgg ON trade_history(apt_nm, sgg_cd)",
        "CREATE INDEX IF NOT EXISTS idx_rent_apt_sgg ON rent_history(apt_nm, sgg_cd)",
        "CREATE INDEX IF NOT EXISTS idx_trade_created ON trade_history(created_at)",
        # 대시보드 /recent 시군구 필터 + 최신순 LIMIT 20 전용
        # (Phase 0 EXPLAIN: idx_trade_ymd backward scan + sgg_cd Filter → 8145 rows filter로 제거됨, 9.7ms)
        "CREATE INDEX IF NOT EXISTS idx_trade_sgg_recent ON trade_history(sgg_cd, deal_year DESC, deal_month DESC, deal_day DESC)",
        "CREATE INDEX IF NOT EXISTS idx_rent_sgg_recent ON rent_history(sgg_cd, deal_year DESC, deal_month DESC, deal_day DESC)",
        # 사용자 행동 로그 — device별 조회 + 이벤트별 집계 + 90일 퍼지(BRIN) + JSONB 분석(GIN)
        "CREATE INDEX IF NOT EXISTS idx_user_event_device_created ON user_event(device_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_user_event_type_created ON user_event(event_type, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_user_event_created_brin ON user_event USING brin(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_user_event_payload_gin ON user_event USING gin(payload jsonb_path_ops)",
        "CREATE INDEX IF NOT EXISTS idx_chat_log_device_created ON chat_log(device_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_chat_log_created_brin ON chat_log USING brin(created_at)",
        # ADR-015 legacy-ID 조회용 (trade_key_mapping·rekey_trades, 배치마다 ~10M행 seq scan 방지).
        # 기동 DDL(create_tables)에서 뺐다 — 일반 CREATE INDEX 는 쓰기를 막는다. 운영은 머지 전
        # 운영자가 같은 정의를 CREATE INDEX CONCURRENTLY 로 먼저 만든다(여기선 IF NOT EXISTS 로 건너뜀).
        "CREATE INDEX IF NOT EXISTS idx_trade_legacy_seq ON trade_history(legacy_apt_seq) WHERE legacy_apt_seq IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_rent_legacy_seq ON rent_history(legacy_apt_seq) WHERE legacy_apt_seq IS NOT NULL",
    ]
    for sql in indexes:
        cur.execute(sql)
        name = sql.split("idx_")[1].split(" ON")[0]
        print(f"  {name} done")
    conn.commit()
    print("All indexes created.")
