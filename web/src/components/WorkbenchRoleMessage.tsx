import { useState, type ReactNode } from "react";
import { ChevronDown } from "lucide-react";

type RoleIdentity = { role: string; caption?: string; roleId?: string; avatar?: ReactNode };

export function WorkbenchRoleMessage({ role, caption = role, roleId = role.toLowerCase(), avatar = role.charAt(0), side, children }: RoleIdentity & {
  side?: "right"; children: ReactNode;
}) {
  return <div className={`wb-step-message${side === "right" ? " wb-user" : ""}`} data-role={roleId}>
    <span className="wb-role-avatar" aria-hidden="true">{avatar}</span>
    <div className="wb-step-message-body">
      <div className="wb-message-label wb-role-name">{caption}</div>
      {children}
    </div>
  </div>;
}

export function WorkbenchRoleDisclosure({ summary, number, status, failed, children, defaultOpen = false, onOpenChange, onSelect, ...identity }: RoleIdentity & {
  summary: string; number?: number | string; status?: string; failed?: boolean; children: ReactNode;
  defaultOpen?: boolean; onOpenChange?: (open: boolean) => void; onSelect?: () => void;
}) {
  const [open, setOpen] = useState(defaultOpen);
  return <WorkbenchRoleMessage {...identity}>
    <details className="wb-tool-call" open={open} onToggle={event => {
      setOpen(event.currentTarget.open);
      onOpenChange?.(event.currentTarget.open);
    }}>
      <summary className="wb-feed-step" onClick={onSelect}>
        {number != null && <span className="wb-step-number">{number}</span>}
        <span className="wb-row-title">{summary}</span>
        {status && <span className="wb-tool-status" data-failed={failed}>{status}</span>}
        <ChevronDown className="wb-action-arrow" size={15} aria-hidden />
      </summary>
      {open && <div className="wb-inline-step">{children}</div>}
    </details>
  </WorkbenchRoleMessage>;
}
