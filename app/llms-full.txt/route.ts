import { buildLlmsFullTxt } from "@/lib/seo/agentMarkdown";
import { listFullNotes } from "@/lib/notes/notesStore";
import { siteUrl } from "@/lib/seo/site";

// 연구노트가 DB에 있으므로 요청 시 생성한다(본문은 notesStore가 나눠 캐시).
export const dynamic = "force-dynamic";

export async function GET() {
  return new Response(buildLlmsFullTxt(siteUrl(), await listFullNotes()), {
    headers: { "Content-Type": "text/plain; charset=utf-8" },
  });
}
