import { afterEach, describe, expect, it, vi } from "vitest";

const findMany = vi.fn();
const unstableCache = vi.fn((fn: unknown) => fn);

vi.mock("@/lib/prisma", () => ({ prisma: { researchNote: { findMany } } }));
vi.mock("next/cache", () => ({ unstable_cache: unstableCache }));

const row = (slug: string) => ({ slug, sections: [], related: [] });

afterEach(() => {
  vi.unstubAllEnvs();
  vi.resetModules();
  unstableCache.mockClear();
  vi.useRealTimers();
  delete (globalThis as { researchNotes?: unknown }).researchNotes;
  findMany.mockReset();
});

describe("listNotes 캐시", () => {
  // 회귀: 며칠 켜 둔 dev 서버가 만료된 캐시(옛 목록)를 먼저 내줘 새로 넣은 노트가 로컬에서만 빠져 보였다.
  // 회귀: dev에서 글을 열 때마다 전체 노트를 원격 DB에서 다시 받아 1~2초씩 멈췄다.
  it("개발 환경에서는 5분 안의 재요청에 DB를 다시 읽지 않는다", async () => {
    vi.stubEnv("NODE_ENV", "development");
    findMany.mockResolvedValue([]);
    const { listNotes } = await import("./notesStore");
    await Promise.all([listNotes(), listNotes()]);
    await listNotes();
    expect(unstableCache).not.toHaveBeenCalled();
    expect(findMany).toHaveBeenCalledTimes(1);
  });

  it("개발 환경에서 5분이 지나면 옛 목록 대신 새로 읽은 목록을 준다", async () => {
    vi.stubEnv("NODE_ENV", "development");
    vi.useFakeTimers();
    findMany.mockResolvedValueOnce([]).mockResolvedValueOnce([{ slug: "new", sections: [], related: [] }]);
    const { listNotes } = await import("./notesStore");
    await listNotes();
    vi.advanceTimersByTime(300_000);
    expect((await listNotes()).map((note) => note.slug)).toEqual(["new"]);
  });

  it("개발 환경에서 보관분에 없는 글은 다시 읽어 찾는다", async () => {
    vi.stubEnv("NODE_ENV", "development");
    findMany.mockResolvedValueOnce([]).mockResolvedValueOnce([{ slug: "new", sections: [], related: [] }]);
    const { listNotes, findNote } = await import("./notesStore");
    await listNotes();
    expect((await findNote("new"))?.slug).toBe("new");
  });

  it("조회 실패는 보관하지 않는다", async () => {
    vi.stubEnv("NODE_ENV", "development");
    findMany.mockRejectedValueOnce(new Error("db")).mockResolvedValueOnce([]);
    const { listNotes } = await import("./notesStore");
    await expect(listNotes()).rejects.toThrow("db");
    await expect(listNotes()).resolves.toEqual([]);
  });

  // 회귀: 본문까지 담은 목록 한 덩어리는 글이 늘면 Next 캐시의 항목당 2MB 한도를 넘어 조용히 저장되지 않는다.
  it("운영 목록은 본문을 읽지 않고 요약만 캐시한다", async () => {
    vi.stubEnv("NODE_ENV", "production");
    findMany.mockResolvedValue([row("a")]);
    const { listNotes } = await import("./notesStore");
    const [note] = await listNotes();
    expect(note).not.toHaveProperty("sections");
    expect(findMany.mock.calls[0][0].select).toBeDefined();
    expect(findMany.mock.calls[0][0].select).not.toHaveProperty("sections");
    expect(findMany.mock.calls[0][0].select).not.toHaveProperty("faq");
    expect(unstableCache).toHaveBeenCalledWith(expect.any(Function), ["research-notes-summaries"], {
      revalidate: 300,
      tags: ["research-notes"],
    });
  });

  it("운영의 글 열기는 그 글 한 편만 읽는다", async () => {
    vi.stubEnv("NODE_ENV", "production");
    findMany.mockResolvedValueOnce([row("a"), row("b")]).mockResolvedValueOnce([row("b")]);
    const { findNote } = await import("./notesStore");
    expect((await findNote("b"))?.sections).toEqual([]);
    expect(findMany.mock.calls[1][0].where.slug).toEqual({ in: ["b"] });
  });

  it("운영에서 목록에 없는 slug는 본문을 조회하지 않는다", async () => {
    vi.stubEnv("NODE_ENV", "production");
    findMany.mockResolvedValueOnce([row("a")]);
    const { findNote } = await import("./notesStore");
    expect(await findNote("no-such")).toBeUndefined();
    expect(findMany).toHaveBeenCalledTimes(1);
  });

  it("운영의 전문 읽기는 100편씩 나눠 캐시한다", async () => {
    vi.stubEnv("NODE_ENV", "production");
    const rows = Array.from({ length: 150 }, (_, index) => row(`n${index}`));
    findMany
      .mockResolvedValueOnce(rows)
      .mockResolvedValueOnce(rows.slice(0, 100))
      .mockResolvedValueOnce(rows.slice(100));
    const { listFullNotes } = await import("./notesStore");
    expect((await listFullNotes()).map((note) => note.slug)).toEqual(rows.map((item) => item.slug));
    expect(findMany.mock.calls.slice(1).map((call) => call[0].where.slug.in.length)).toEqual([100, 50]);
  });
});
