import { t } from "@/lib/locale";
import { useLocale } from "@/lib/useLocale";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { deviceLabel, getHealth, listDevices } from "@/api/client";
import type { DeviceInfo } from "@/api/types";

export function DeviceView() {
  useLocale();
  const devices = useQuery({
    queryKey: ["devices"],
    queryFn: listDevices,
    refetchInterval: 3000,
  });
  const health = useQuery({ queryKey: ["health"], queryFn: getHealth, refetchInterval: 5000 });

  const rows = devices.data ?? [];
  const groups = new Map<string, DeviceInfo[]>();
  for (const row of rows) {
    const key = row.desktop_id ? `desktop:${row.desktop_id}` : `device:${row.key}`;
    const group = groups.get(key);
    if (group) group.push(row);
    else groups.set(key, [row]);
  }
  const mode = (health.data?.driver as { mode?: string } | undefined)?.mode;

  return (
    <div className="grid gap-4 lg:grid-cols-[1fr_320px] font-mono">
      <Card className="border-border bg-bg-1">
        <CardHeader className="pb-2">
          <div className="flex items-center gap-2">
            <CardTitle className="font-mono text-xs uppercase tracking-wider text-text-mute">
              <span className="mr-1 inline-block h-1.5 w-1.5 rounded-full bg-cyan" />
              devices
            </CardTitle>
            <Badge variant="outline" className="border-border bg-bg-2 text-text-mute">
              {rows.length} online
            </Badge>
            {mode ? (
              <Badge variant="outline" className="border-border bg-bg-2 text-text-mute">
                {mode}
              </Badge>
            ) : null}
          </div>
          <CardDescription className="font-mono text-[10px] uppercase tracking-wider text-text-mute">
            binding key = hub/serial on remote · model / market name display-only
          </CardDescription>
        </CardHeader>
        <CardContent>
          {devices.isLoading && (
            <div className="text-xs text-text-mute">loading…</div>
          )}
          {devices.isError && (
            <div className="text-xs text-err">— backend unreachable</div>
          )}
          {!devices.isLoading && rows.length === 0 && (
            <div className="text-xs text-text-mute">
              {t("没有在线设备，请到设置连接 Android 或 iPhone。")}
            </div>
          )}
          {rows.length > 0 && (
            <div className="overflow-x-auto rounded border border-border">
              <table className="w-full text-left text-[11px]">
                <thead className="bg-bg-2 text-[10px] uppercase tracking-wide text-text-mute">
                  <tr>
                    <th className="px-2 py-1.5 font-normal">display</th>
                    <th className="px-2 py-1.5 font-normal">hub</th>
                    <th className="px-2 py-1.5 font-normal">serial</th>
                    <th className="px-2 py-1.5 font-normal">model</th>
                    <th className="px-2 py-1.5 font-normal">status</th>
                  </tr>
                </thead>
                {Array.from(groups, ([key, group]) => (
                <tbody key={key}>
                  {group[0]?.desktop_id && (
                    <tr className="border-t border-border bg-bg-2">
                      <th colSpan={5} scope="rowgroup" className="px-2 py-1.5 text-text">
                        {group[0].desktop_id}
                      </th>
                    </tr>
                  )}
                  {group.map((d) => (
                    <tr key={d.key} className="border-t border-border">
                      <td className="px-2 py-1.5 text-text">{deviceLabel(d)}</td>
                      <td className="px-2 py-1.5 text-text-mute">{d.driver_id}</td>
                      <td className="px-2 py-1.5 text-cyan">{d.serial}</td>
                      <td className="px-2 py-1.5 text-text-mute">{d.model || "—"}</td>
                      <td className="px-2 py-1.5">
                        {d.busy && d.busy_task_id ? (
                          <Link
                            to={`/tasks/${d.busy_task_id}`}
                            className="text-amber underline-offset-2 hover:underline"
                          >
                            busy → {d.busy_task_id.slice(0, 8)}
                          </Link>
                        ) : (
                          <span className="text-neon">idle</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
                ))}
              </table>
            </div>
          )}
        </CardContent>
      </Card>

      <Card className="border-border bg-bg-1">
        <CardHeader className="pb-2">
          <CardTitle className="font-mono text-xs uppercase tracking-wider text-text-mute">
            <span className="mr-1 inline-block h-1.5 w-1.5 rounded-full bg-amber" />
            {t("任务画面")}</CardTitle>
          <CardDescription className="font-mono text-[10px] uppercase tracking-wider text-text-mute">
            {t("已保存的观测截图")}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-2 text-[12px]">
          <p className="text-text-mute">
            {t("打开任务详情，可在右侧查看观测截图。开启“跟随最新步骤”会随任务记录更新；选择历史步骤或模型输入图片可回看对应画面。")}</p>
          <p className="text-[10px] uppercase tracking-wider text-text-mute">
            {t("截图属于历史记录，不能据此确认手机当前状态。")}</p>
        </CardContent>
      </Card>
    </div>
  );
}
