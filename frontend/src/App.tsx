import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { type CaseDetail, type CaseSummary, get } from "./api";
import { CaseList, type Filters, matches } from "./CaseList";
import { CaseView } from "./CaseView";

type Route = { id: string | null; filters: Filters };

function readRoute(): Route {
  const query = new URLSearchParams(location.search);
  return {
    id: location.pathname.match(/^\/case\/([\w-]+)$/)?.[1] ?? null,
    filters: { q: query.get("q") ?? "", client: query.get("client") ?? "", show: query.get("show") ?? "" },
  };
}

function href({ id, filters }: Route) {
  const query = new URLSearchParams(Object.entries(filters).filter(([, value]) => value)).toString();
  return `${id ? `/case/${id}` : "/"}${query ? `?${query}` : ""}`;
}

const wideQuery = matchMedia("(min-width: 900px)");

function useWide() {
  const [wide, setWide] = useState(wideQuery.matches);
  useEffect(() => {
    const update = () => setWide(wideQuery.matches);
    wideQuery.addEventListener("change", update);
    return () => wideQuery.removeEventListener("change", update);
  }, []);
  return wide;
}

export function App() {
  const [route, setRoute] = useState(readRoute);
  const [cases, setCases] = useState<CaseSummary[] | null>(null);
  const [item, setItem] = useState<CaseDetail | null>(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const search = useRef<HTMLInputElement>(null);
  const main = useRef<HTMLElement>(null);
  const wide = useWide();

  const go = useCallback((next: Route, replace = false) => {
    history[replace ? "replaceState" : "pushState"](null, "", href(next));
    setRoute(next);
  }, []);

  useEffect(() => {
    const update = () => setRoute(readRoute());
    addEventListener("popstate", update);
    return () => removeEventListener("popstate", update);
  }, []);

  useEffect(() => {
    get<{ cases: CaseSummary[] }>("/api/cases").then(
      (data) => setCases(data.cases),
      (reason: Error) => setError(reason.message),
    );
  }, [attempt]);

  const visible = useMemo(() => (cases ?? []).filter((entry) => matches(entry, route.filters)), [cases, route.filters]);
  // A wide screen has room for a case beside the list, so it never starts on an empty pane.
  const openId = route.id ?? (wide ? (visible[0]?.id ?? null) : null);

  useEffect(() => {
    if (!openId) {
      setItem(null);
      return;
    }
    const controller = new AbortController();
    setError("");
    // The previous case stays on screen until the next one arrives, so nothing flashes.
    get<CaseDetail>(`/api/cases/${openId}`, controller.signal).then(setItem, (reason: Error) => {
      if (reason.name === "AbortError") return;
      setItem(null);
      setError(reason.message);
    });
    return () => controller.abort();
  }, [openId, attempt]);

  useEffect(() => {
    document.title = item ? `${item.client}, ${item.id} | Campaign review` : "Campaign review";
  }, [item]);

  const index = visible.findIndex((entry) => entry.id === openId);
  const step = useCallback(
    (by: number) => {
      const target = visible[index < 0 ? 0 : index + by];
      if (target) go({ id: target.id, filters: route.filters }, true);
    },
    [visible, index, go, route.filters],
  );

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.ctrlKey || event.metaKey || event.altKey || document.querySelector("dialog[open]")) return;
      if ((event.target as HTMLElement).closest("input, select, textarea, video")) return;
      if (event.key === "j") step(1);
      else if (event.key === "k") step(-1);
      else if (event.key === "/" && search.current?.offsetParent) {
        event.preventDefault();
        search.current.focus();
      }
    };
    addEventListener("keydown", onKey);
    return () => removeEventListener("keydown", onKey);
  }, [step]);

  const failure = error && (
    <div className="message" role="alert">
      <h1>Could not load this</h1>
      <p>{error}</p>
      <button className="button" onClick={() => { setError(""); setAttempt(attempt + 1); }}>Try again</button>
    </div>
  );

  return (
    <div className="app" data-open={route.id !== null}>
      <a className="skip" href="#case" onClick={(event) => { event.preventDefault(); main.current?.focus(); }}>Skip to case</a>
      <CaseList
        cases={cases}
        visible={visible}
        filters={route.filters}
        openId={openId}
        searchRef={search}
        linkTo={(id) => href({ id, filters: route.filters })}
        onOpen={(id) => go({ id, filters: route.filters })}
        onFilter={(filters) => {
          const open = visible[index];
          go({ id: open && matches(open, filters) ? route.id : null, filters }, true);
        }}
        failure={!wide && !route.id && failure}
      />
      <main className="detail" id="case" ref={main} tabIndex={-1}>
        {failure || (item && openId && (
          <CaseView
            key={item.id}
            item={item}
            position={index < 0 ? "" : `${index + 1} of ${visible.length}`}
            onBack={() => go({ id: null, filters: route.filters })}
            onPrevious={index > 0 ? () => step(-1) : undefined}
            onNext={index < visible.length - 1 ? () => step(1) : undefined}
          />
        )) || (cases && !visible.length && (
          <div className="message">
            <h1>No case to show</h1>
            <p>No case matches these filters.</p>
          </div>
        ))}
      </main>
    </div>
  );
}
