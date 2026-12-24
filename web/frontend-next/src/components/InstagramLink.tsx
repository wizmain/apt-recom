"use client";

import { logEvent } from "@/lib/logEvent";
import { INSTAGRAM_PROFILE_URL } from "@/lib/site";

/**
 * 공식 인스타그램 링크 — 사이트 방문자를 팔로워로 잇는 경로.
 * 콘텐츠 화면에만 둔다: SiteNav 는 단지 상세에서 이미 알약 3개라 390px 폭에서 넘친다.
 */
export function InstagramLink({
  placement,
}: {
  placement: "content_index" | "content_detail";
}) {
  return (
    <a
      href={INSTAGRAM_PROFILE_URL}
      target="_blank"
      rel="noopener noreferrer"
      onClick={() => logEvent("instagram_profile_click", { placement })}
      className="mt-4 inline-flex items-center gap-1.5 text-sm font-semibold text-blue-600 hover:underline"
    >
      <span aria-hidden>📷</span> 인스타그램에서 새 카드 받아보기
    </a>
  );
}
