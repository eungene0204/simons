import { afterEach, describe, expect, it, vi } from "vitest";
import {
  buildHomeJsonLd,
  buildOpenGraph,
  HOME_FAQ_KO,
  robotsDisallowPaths,
  serializeJsonLd,
  SITE_DESCRIPTION,
  SITE_TITLE,
  siteUrl,
  siteVerification,
} from "./site";

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("siteUrl", () => {
  it("uses the DOMAIN env when set and the canonical www host otherwise", () => {
    vi.stubEnv("DOMAIN", "staging.nullstock.im");
    expect(siteUrl()).toBe("https://staging.nullstock.im");
    vi.stubEnv("DOMAIN", "");
    expect(siteUrl()).toBe("https://www.nullstock.im");
  });
});

describe("site copy", () => {
  it("leads the Korean title and description with the target search terms", () => {
    expect(SITE_TITLE.ko).toMatch(/퀀트/);
    expect(SITE_TITLE.ko).toMatch(/백테스트/);
    expect(SITE_DESCRIPTION.ko).toMatch(/퀀트/);
    expect(SITE_DESCRIPTION.ko).toMatch(/백테스트/);
  });

  it("keeps the Korean description within 80 characters (Naver Search Advisor, 2026-11-05)", () => {
    expect(SITE_DESCRIPTION.ko.length).toBeLessThanOrEqual(80);
  });

  it("never uses recommendation or forecast wording (regulatory guard)", () => {
    const copy = [SITE_TITLE.ko, SITE_DESCRIPTION.ko, ...Object.values(buildHomeJsonLd("ko")).map(String)].join(" ");
    expect(copy).not.toMatch(/추천|유망|보장|전망/);
  });
});

describe("buildOpenGraph", () => {
  it("fills siteName and locale per language so page-level overrides keep them", () => {
    expect(buildOpenGraph("ko", { title: "T", description: "D", url: "/" })).toMatchObject({
      type: "website",
      siteName: "널스탁",
      locale: "ko_KR",
      title: "T",
      description: "D",
      url: "/",
    });
    expect(buildOpenGraph("en", { title: "T", description: "D", url: "/us" })).toMatchObject({
      siteName: "NullStock",
      locale: "en_US",
      url: "/us",
    });
  });

  it("carries the share image so page-level overrides do not drop it", () => {
    // 2026-11-04 — 하위 페이지가 openGraph를 덮으면 루트 opengraph-image.png를 물려받지 못했다.
    expect(buildOpenGraph("ko", { title: "T", description: "D", url: "/guide" }).images).toEqual([
      { url: "/opengraph-image.png", width: 1200, height: 630, alt: "널스탁" },
    ]);
  });
});

describe("siteVerification", () => {
  it("returns undefined when neither token is configured", () => {
    expect(siteVerification({})).toBeUndefined();
    expect(siteVerification({ GOOGLE_SITE_VERIFICATION: "  ", NAVER_SITE_VERIFICATION: "" })).toBeUndefined();
  });

  it("maps Google and Naver tokens to their meta names", () => {
    expect(siteVerification({ GOOGLE_SITE_VERIFICATION: "g-1", NAVER_SITE_VERIFICATION: "n-1" })).toEqual({
      google: "g-1",
      other: { "naver-site-verification": "n-1" },
    });
    expect(siteVerification({ NAVER_SITE_VERIFICATION: "n-1" })).toEqual({
      other: { "naver-site-verification": "n-1" },
    });
  });
});

describe("buildHomeJsonLd FAQ", () => {
  const types = (withFaq: boolean) =>
    (buildHomeJsonLd("ko", "https://www.nullstock.im", { withFaq })["@graph"] as Array<Record<string, unknown>>).map(
      (node) => node["@type"],
    );

  it("adds FAQPage only when the FAQ is visible on the page", () => {
    expect(types(false)).not.toContain("FAQPage");
    expect(types(true)).toContain("FAQPage");
  });

  it("carries exactly the visible FAQ strings", () => {
    const graph = buildHomeJsonLd("ko", "https://www.nullstock.im", { withFaq: true })["@graph"] as Array<
      Record<string, unknown>
    >;
    const faq = graph.find((node) => node["@type"] === "FAQPage") as { mainEntity: Array<Record<string, any>> };
    expect(faq.mainEntity.map((q) => [q.name, q.acceptedAnswer.text])).toEqual(HOME_FAQ_KO.map((i) => [i.q, i.a]));
  });
});

describe("buildHomeJsonLd", () => {
  it("links Organization, WebSite and WebApplication on the regional home URL", () => {
    const ko = buildHomeJsonLd("ko", "https://www.nullstock.im");
    const graph = ko["@graph"] as Array<Record<string, unknown>>;
    expect(graph.map((node) => node["@type"])).toEqual(["Organization", "WebSite", "WebApplication"]);
    expect(graph[0]).toMatchObject({
      "@id": "https://www.nullstock.im/#organization",
      name: "널스탁",
      logo: "https://www.nullstock.im/nullStock.png",
      sameAs: ["https://x.com/nullStockx", "https://blog.naver.com/nullstock"],
    });
    expect(graph[1]).toMatchObject({ url: "https://www.nullstock.im", inLanguage: "ko-KR" });
    expect(graph[2]).toMatchObject({
      applicationCategory: "FinanceApplication",
      offers: { price: "0", priceCurrency: "KRW" },
      publisher: { "@id": "https://www.nullstock.im/#organization" },
    });

    const en = buildHomeJsonLd("en", "https://www.nullstock.im");
    const enGraph = en["@graph"] as Array<Record<string, unknown>>;
    expect(enGraph[1]).toMatchObject({ url: "https://www.nullstock.im/us", inLanguage: "en-US" });
    expect(enGraph[2]).toMatchObject({ offers: { priceCurrency: "USD" } });
  });

  it("escapes < so the JSON cannot close the script tag early", () => {
    expect(serializeJsonLd({ a: "</script>" })).toBe('{"a":"\\u003c/script>"}');
  });
});

describe("robotsDisallowPaths", () => {
  it("blocks every private app path under both region prefixes", () => {
    const paths = robotsDisallowPaths();
    for (const path of ["/api/", "/console", "/dashboard", "/backtest", "/virtual-account", "/login"]) {
      expect(paths).toContain(path);
      expect(paths).toContain(`/us${path}`);
    }
    expect(paths).not.toContain("/");
    expect(paths).not.toContain("/pricing");
  });
});
