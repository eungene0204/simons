// 연구노트 DB 조회 — 노트 정본은 ResearchNote 테이블이다(배포 없이 행만 넣으면 반영).
// 운영은 5분 캐시한다(unstable_cache). 항목 하나가 2MB를 넘으면 Next가 조용히 저장하지 않으므로
// 목록은 본문 없는 요약만, 본문은 필요한 글만 따로 담는다(페이지·sitemap·RSS·llms.txt가 같은 캐시를 공유).
// 빌드 시점에는 DB를 읽지 않는다(호출하는 라우트가 모두 force-dynamic).

import { unstable_cache } from "next/cache";
import type { ArticleSummary, GuideArticle } from "@/lib/guide/articles";
import { rowToNote, rowToSummary } from "./noteRow";
import { prisma } from "@/lib/prisma";

export const NOTES_REVALIDATE_SECONDS = 300;
export const NOTES_CACHE_TAG = "research-notes";
/** 전문(llms-full.txt)을 담는 캐시 한 칸의 글 수 — 2026-12 기준 글당 약 5KB라 칸당 0.5MB 안팎이다. */
export const NOTES_CACHE_CHUNK = 100;

const PUBLISHED = { status: "PUBLISHED" } as const;
const LIST_ORDER = [{ published: "desc" as const }, { sortKey: "asc" as const }, { slug: "asc" as const }];
const CACHE_OPTIONS = { revalidate: NOTES_REVALIDATE_SECONDS, tags: [NOTES_CACHE_TAG] };
const IS_PRODUCTION = process.env.NODE_ENV === "production";

async function queryPublishedNotes(): Promise<GuideArticle[]> {
  const rows = await prisma.researchNote.findMany({ where: PUBLISHED, orderBy: LIST_ORDER });
  return rows.map(rowToNote);
}

async function querySummaries(): Promise<ArticleSummary[]> {
  const rows = await prisma.researchNote.findMany({
    where: PUBLISHED,
    orderBy: LIST_ORDER,
    select: { slug: true, title: true, description: true, summary: true, published: true, updated: true, related: true },
  });
  return rows.map(rowToSummary);
}

async function queryNotesBySlugs(slugs: string[]): Promise<GuideArticle[]> {
  const rows = await prisma.researchNote.findMany({
    where: { ...PUBLISHED, slug: { in: slugs } },
    orderBy: LIST_ORDER,
  });
  return rows.map(rowToNote);
}

// dev 전용 메모리 보관 — 조회 한 번이 전체 본문(1MB 이상)을 원격 DB에서 받아 1초 안팎이 걸린다.
// unstable_cache와 달리 만료되면 옛 목록을 주지 않고 새로 받아 온다. 라우트별 모듈 재평가에도 남게 globalThis에 둔다.
const devStore = globalThis as unknown as {
  researchNotes?: { fetchedAt: number; notes: Promise<GuideArticle[]> };
};

function listNotesInDev(): Promise<GuideArticle[]> {
  const cached = devStore.researchNotes;
  if (cached && Date.now() - cached.fetchedAt < NOTES_REVALIDATE_SECONDS * 1000) return cached.notes;
  // 진행 중인 조회를 보관해 같은 요청의 generateMetadata·본문이 한 번만 읽는다.
  const notes = queryPublishedNotes();
  devStore.researchNotes = { fetchedAt: Date.now(), notes };
  notes.catch(() => {
    devStore.researchNotes = undefined;
  });
  return notes;
}

/** 공개(PUBLISHED) 노트의 요약 — 최신 게시일 순, 같은 날은 sortKey 순.
 *  unstable_cache는 만료 후 첫 요청에 옛 목록을 주고 뒤에서 갱신한다 — 며칠 켜 둔 dev 서버가 그 사이 DB에 넣은
 *  노트를 첫 화면에서 빠뜨렸다(2026-11-05). 그래서 dev는 위의 메모리 보관(전문)을 쓴다. */
export const listNotes: () => Promise<ArticleSummary[]> = IS_PRODUCTION
  ? unstable_cache(querySummaries, ["research-notes-summaries"], CACHE_OPTIONS)
  : listNotesInDev;

// 인자(slug 목록)가 캐시 키에 들어간다.
const cachedNotesBySlugs = IS_PRODUCTION
  ? unstable_cache(queryNotesBySlugs, ["research-notes-by-slug"], CACHE_OPTIONS)
  : queryNotesBySlugs;

export async function findNote(slug: string): Promise<GuideArticle | undefined> {
  if (IS_PRODUCTION) {
    // 목록에 없는 slug는 DB에 묻지도 캐시에 남기지도 않는다.
    if (!(await listNotes()).some((note) => note.slug === slug)) return undefined;
    return (await cachedNotesBySlugs([slug]))[0];
  }
  const note = (await listNotesInDev()).find((item) => item.slug === slug);
  if (note) return note;
  // dev: 방금 DB에 넣은 글은 보관분에 없다 — 한 번 다시 읽는다.
  devStore.researchNotes = undefined;
  return (await listNotesInDev()).find((item) => item.slug === slug);
}

/** 본문까지 담은 공개 노트 전체(llms-full.txt 전용). */
export async function listFullNotes(): Promise<GuideArticle[]> {
  if (!IS_PRODUCTION) return listNotesInDev();
  const slugs = (await listNotes()).map((note) => note.slug);
  const chunks: Promise<GuideArticle[]>[] = [];
  for (let start = 0; start < slugs.length; start += NOTES_CACHE_CHUNK) {
    chunks.push(cachedNotesBySlugs(slugs.slice(start, start + NOTES_CACHE_CHUNK)));
  }
  return (await Promise.all(chunks)).flat();
}
