import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import { getTaskSkillLinks } from "@/api/client";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { candidateStatusLabel } from "@/lib/learningTraces";
import { t } from "@/lib/locale";
import { useLocale } from "@/lib/useLocale";

export function TaskSkillLinks({ taskId, showCandidates = true }: { taskId: string; showCandidates?: boolean }) {
  useLocale();
  const q = useQuery({
    queryKey: ["skill-links", taskId],
    queryFn: () => getTaskSkillLinks(taskId),
    enabled: !!taskId,
    refetchInterval: query => showCandidates && query.state.data?.pending.some(item => item.status === "pending") ? 5000 : false,
  });
  const data = q.data;
  if (!data) return null;
  const candidates = showCandidates ? data.pending : [];
  if (data.skill_ids.length === 0 && candidates.length === 0) return null;

  const usedSkills = data.skill_ids.map(id => <Link key={id}
    to={`/skills?id=${encodeURIComponent(id)}&tab=canonical`}
    className="text-cyan underline-offset-2 hover:underline break-all">{id}</Link>);

  if (!showCandidates) return <details className="wb-learning-used">
    <summary>{t("本任务使用的 Skill")} <span>{data.skill_ids.length}</span></summary>
    <div className="flex flex-wrap gap-x-3 gap-y-1">{usedSkills}</div>
  </details>;

  return (
    <Card className="border-border bg-bg-1">
      <CardHeader className="pb-2">
        <CardTitle className="font-mono text-[11px] uppercase tracking-wide text-text-mute">
          {t("关联 Skill")}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-2 font-mono text-xs">
        {data.skill_ids.length > 0 && (
          <div className="flex flex-wrap gap-2">
            <span className="text-text-mute">{t("本任务使用的 Skill")}</span>
            {usedSkills}
          </div>
        )}
        {candidates.length > 0 && (
          <div className="flex flex-wrap gap-2">
            <span className="text-text-mute">{t("Skill 候选")}</span>
            {candidates.map((item) => (
              <Link
                key={item.id}
                to={`/skills?id=${encodeURIComponent(item.id)}&tab=pending`}
                className={`${item.status === "pending" ? "text-amber" : "text-cyan"} underline-offset-2 hover:underline`}
              >
                {item.id} · {t(candidateStatusLabel(item.status))}
              </Link>
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  );
}
