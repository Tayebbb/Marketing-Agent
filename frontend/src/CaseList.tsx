import { type MouseEvent, type ReactNode, type RefObject, useEffect, useMemo, useRef } from "react";
import type { CaseSummary } from "./api";
import { usd } from "./format";
import { Icon } from "./Icon";

export type Filters = { q: string; client: string; show: string };

const views: Record<string, { label: string; test: (item: CaseSummary) => boolean }> = {
  review: { label: "Needs review", test: (item) => item.needs_review },
  held: { label: "Money held back", test: (item) => item.allocated_cents < item.budget_cents },
  warn: { label: "Evaluator warnings", test: (item) => item.verdict === "WARN" || item.verdict === "FAIL" },
};

export function matches(item: CaseSummary, { q, client, show }: Filters) {
  if (client && item.client !== client) return false;
  if (views[show] && !views[show].test(item)) return false;
  const text = `${item.id} ${item.id.replace("_", " ")} ${item.client} ${item.campaign} ${item.question}`.toLowerCase();
  return q.toLowerCase().split(/\s+/).every((word) => text.includes(word));
}

type Props = {
  cases: CaseSummary[] | null;
  visible: CaseSummary[];
  filters: Filters;
  openId: string | null;
  searchRef: RefObject<HTMLInputElement | null>;
  linkTo: (id: string) => string;
  onOpen: (id: string) => void;
  onFilter: (filters: Filters) => void;
  failure: ReactNode;
};

export function CaseList({ cases, visible, filters, openId, searchRef, linkTo, onOpen, onFilter, failure }: Props) {
  const current = useRef<HTMLAnchorElement>(null);
  const clients = useMemo(() => [...new Set((cases ?? []).map((item) => item.client))].sort((a, b) => a.localeCompare(b)), [cases]);
  const filtered = Boolean(filters.q || filters.client || filters.show);

  useEffect(() => {
    // Braces matter: newer Chrome returns a Promise here, which React would take for a cleanup function.
    current.current?.scrollIntoView({ block: "nearest" });
  }, [openId, cases]);

  const open = (event: MouseEvent, id: string) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey) return;
    event.preventDefault();
    onOpen(id);
  };

  return (
    <nav className="list" aria-label="Cases">
      <div className="list__head">
        <div className="list__title">
          <strong>Campaign review</strong>
          <span className="muted" role="status">
            {cases && (filtered ? `${visible.length} of ${cases.length} cases` : `${cases.length} cases`)}
          </span>
        </div>
        <label className="search">
          <Icon name="search" />
          <span className="sr-only">Search cases</span>
          <input
            ref={searchRef}
            type="search"
            placeholder="Search client, case or request"
            value={filters.q}
            onChange={(event) => onFilter({ ...filters, q: event.target.value })}
          />
        </label>
        <div className="filters">
          <select aria-label="Show" value={filters.show} onChange={(event) => onFilter({ ...filters, show: event.target.value })}>
            <option value="">All decisions</option>
            {Object.entries(views).map(([key, view]) => (
              <option key={key} value={key}>{view.label} ({(cases ?? []).filter(view.test).length})</option>
            ))}
          </select>
          <select aria-label="Client" value={filters.client} onChange={(event) => onFilter({ ...filters, client: event.target.value })}>
            <option value="">All clients</option>
            {clients.map((client) => <option key={client}>{client}</option>)}
          </select>
        </div>
      </div>
      <div className="list__scroll">
        {failure}
        <ul>
          {visible.map((item) => (
            <li key={item.id}>
              <a
                ref={item.id === openId ? current : undefined}
                className="row"
                href={linkTo(item.id)}
                aria-current={item.id === openId ? "page" : undefined}
                onClick={(event) => open(event, item.id)}
              >
                <span className="row__top">
                  <span className="row__client">{item.client}</span>
                  <span className="row__money">
                    {usd(item.allocated_cents)}
                    {item.allocated_cents < item.budget_cents && <span className="muted"> of {usd(item.budget_cents)}</span>}
                  </span>
                </span>
                <span className="row__question">{item.question}</span>
                {item.needs_review && <span className="tag" data-tone="warn"><Icon name="warn" />Needs review</span>}
              </a>
            </li>
          ))}
        </ul>
        {cases && !visible.length && (
          <div className="empty">
            <p>No case matches.</p>
            <button className="button" onClick={() => onFilter({ q: "", client: "", show: "" })}>Clear filters</button>
          </div>
        )}
      </div>
    </nav>
  );
}
