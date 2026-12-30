import { Fragment, type ReactNode, useEffect, useRef, useState } from "react";
import type { Ad, CaseDetail, Comparison, Option } from "./api";
import { day, decision, goal, limitText, metricLabel, metricValue, outcome, placement, readable, sentence, usd, words } from "./format";
import { Icon } from "./Icon";

type Props = {
  item: CaseDetail;
  position: string;
  onBack: () => void;
  onPrevious?: () => void;
  onNext?: () => void;
};

export function CaseView({ item, position, onBack, onPrevious, onNext }: Props) {
  const [preview, setPreview] = useState<string | null>(null);
  const top = useRef<HTMLDivElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const held = item.budget_cents - item.allocated_cents;
  const flagged = (["evidence", "reasoning", "decision"] as const).filter((axis) => item.evaluation && item.evaluation[axis] !== "PASS");

  useEffect(() => {
    top.current?.scrollIntoView();
    // On small screens the case replaces the list, so focus has to move with it.
    if (!matchMedia("(min-width: 900px)").matches) heading.current?.focus({ preventScroll: true });
  }, []);

  return (
    <div className="case" ref={top}>
      <div className="case__bar">
        <button className="button case__back" onClick={onBack}><Icon name="back" />Cases</button>
        <p className="muted case__id"><span className="ink">{item.client}</span> · {item.id}</p>
        <div className="case__step">
          <span className="muted">{position}</span>
          <button className="button button--icon" onClick={onPrevious} disabled={!onPrevious} aria-label="Previous case" title="Previous case (K)"><Icon name="back" /></button>
          <button className="button button--icon" onClick={onNext} disabled={!onNext} aria-label="Next case" title="Next case (J)"><Icon name="next" /></button>
        </div>
      </div>

      <header>
        <h1 ref={heading} tabIndex={-1}>{decision(item.allocated_cents, item.budget_cents)}</h1>
        <p className="lead">{goal(item)}</p>
        <div className="budget" aria-hidden="true">
          {item.options.filter((option) => option.allocated_cents).map((option) => (
            <span key={option.scope_id + option.ad_id} className="budget__funded" style={{ flexGrow: option.allocated_cents }} />
          ))}
          {held > 0 && <span className="budget__held" style={{ flexGrow: held }} />}
        </div>
        <ul className="legend">
          {item.options.filter((option) => option.allocated_cents).map((option) => (
            <li key={option.scope_id + option.ad_id}><i />{usd(option.allocated_cents)} <span className="muted">{option.ad_id}, {placement(option).where}</span></li>
          ))}
          {held > 0 && <li><i data-held />{usd(held)} <span className="muted">unallocated</span></li>}
        </ul>
      </header>

      <section>
        <h2>Request</h2>
        <p className="prose">{item.question}</p>
        <p className="muted">Evidence up to {day(item.as_of)}. Decision due {day(item.decision_deadline)}.</p>
      </section>

      <section>
        <h2>Options compared <span className="muted">Past results at the cutoff</span></h2>
        <ul className="options">
          {item.options.map((option) => (
            <OptionRow key={option.scope_id + option.ad_id} option={option} ad={item.ads[option.ad_id]} onPreview={() => setPreview(option.ad_id)} />
          ))}
        </ul>
      </section>

      <section>
        <h2>Rationale</h2>
        <Rationale text={item.rationale} />
      </section>

      {item.comparisons.length + item.creative.length > 0 && (
        <section>
          <h2>Tests and creative</h2>
          <div className="notes">
            {item.comparisons.map((comparison, index) => <Test key={index} comparison={comparison} />)}
            {item.creative.map((idea, index) => (
              <article key={index}>
                <h3>Creative idea for {idea.ad_variant_id}</h3>
                <p className="prose">{readable(idea.proposed_change)}</p>
                {idea.reason && <p className="prose muted">{readable(idea.reason)}</p>}
              </article>
            ))}
          </div>
        </section>
      )}

      <section>
        <h2>Checks</h2>
        <ul className="checks">
          <Check ok={item.verifiers_passed}>{item.verifiers_passed ? "Both verifiers passed" : "A verifier failed"}</Check>
          {item.evaluation && (
            <Check ok={!flagged.length}>
              {flagged.length ? `Evaluator flagged ${flagged.join(" and ")}` : "Evaluator passed evidence, reasoning and decision"}
              {flagged.length > 0 && <span className="muted">{readable(item.evaluation.reason)}</span>}
            </Check>
          )}
        </ul>
        <details>
          <summary>Sources <span className="muted">{item.sources.length}</span></summary>
          <dl className="sources">
            {item.sources.map((source, index) => (
              <div key={index}><dt>{source.source_id}</dt><dd>{readable(source.detail)}</dd></div>
            ))}
          </dl>
        </details>
        {item.brief && (
          <details>
            <summary>Client brief</summary>
            <Brief text={item.brief} />
          </details>
        )}
      </section>

      {preview && item.ads[preview] && <Preview id={preview} ad={item.ads[preview]} onClose={() => setPreview(null)} />}
    </div>
  );
}

const Check = ({ ok, children }: { ok: boolean; children: ReactNode }) => (
  <li data-tone={ok ? "good" : "warn"}><Icon name={ok ? "good" : "warn"} /><div>{children}</div></li>
);

function OptionRow({ option, ad, onPreview }: { option: Option; ad?: Ad; onPreview: () => void }) {
  const result = outcome(option);
  const place = placement(option);
  const media = ad?.media[0];
  const gated = option.gate.state === "BLOCKED" || option.gate.state === "REVIEW_REQUIRED";
  return (
    <li className="option">
      <button className="thumb" onClick={onPreview} disabled={!ad} aria-label={`Open creative ${option.ad_id}`}>
        {media?.kind === "image" && <img src={media.url} alt="" loading="lazy" />}
        {media?.kind === "video" && <><video src={`${media.url}#t=0.5`} preload="metadata" muted playsInline tabIndex={-1} /><Icon name="play" /></>}
        {!media && <span>Text</span>}
      </button>
      <div className="option__name">
        <h3>{option.ad_id} <span>{place.where}</span></h3>
        <p className="muted">{place.how}</p>
      </div>
      <dl className="option__metrics">
        <div>
          <dt>{metricLabel(option.primary.name)}</dt>
          <dd>{metricValue(option.primary)}</dd>
          {option.outcomes !== null && option.primary.name !== "max_confirmed_outcomes" && <dd className="muted">{option.outcomes.toLocaleString("en-US")} outcomes, {usd(option.spend_cents)} spent</dd>}
        </div>
        <div>
          <dt>{sentence(words(option.secondary.name))}</dt>
          <dd>{metricValue(option.secondary)}</dd>
          <dd className="muted">{limitText(option.secondary)}</dd>
        </div>
      </dl>
      <p className="option__result" data-tone={result.tone}>
        {option.allocated_cents > 0 && <strong>{usd(option.allocated_cents)}</strong>}
        <span><Icon name={result.tone} />{result.text}</span>
      </p>
      {gated && (
        <details className="option__gate">
          <summary>{option.gate.state === "BLOCKED" ? `Rule: ${option.gate.requirement}` : sentence(option.gate.requirement ?? "Review reason")}</summary>
          <dl className="sources">
            {option.gate.evidence.filter((source) => !source.detail.startsWith("[scope]")).map((source, index) => (
              <div key={index}><dt>{source.source_id}</dt><dd>{source.detail.replace(/^\[\w+\] /, "")}</dd></div>
            ))}
            {option.gate.reasons.map((reason) => <div key={reason}><dt>Finding</dt><dd>{reason}</dd></div>)}
          </dl>
        </details>
      )}
    </li>
  );
}

function Rationale({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const long = text.length > 420;
  return (
    <>
      <p className="prose" id="rationale" data-clamp={long && !open}>
        {readable(text).split(/(\[[^\]]*\])/).map((part, index) =>
          index % 2 ? <span key={index} className="cite">{part}</span> : <Fragment key={index}>{part}</Fragment>,
        )}
      </p>
      {long && <button className="link" aria-expanded={open} aria-controls="rationale" onClick={() => setOpen(!open)}>{open ? "Show less" : "Read all"}</button>}
    </>
  );
}

function Test({ comparison }: { comparison: Comparison }) {
  const done = comparison.status === "analyzed";
  return (
    <article>
      <h3>{done ? `Completed test ${comparison.comparison_id}` : "Proposed test"}</h3>
      {done && comparison.results ? (
        <ul className="arms">
          {comparison.results.map((arm) => (
            <li key={arm.arm_id}>
              <span>{arm.arm_id} <span className="muted">{arm.ad_variant_ids.join(", ")}</span></span>
              <strong>{metricValue(arm.primary)}</strong>
              <span className="muted">{metricLabel(arm.primary.name)}</span>
              <span className="muted">{sentence(words(arm.secondary.name))} {metricValue(arm.secondary)}, {limitText(arm.secondary)}</span>
            </li>
          ))}
        </ul>
      ) : (
        <ol className="plain">{comparison.arms.map((arm) => <li key={arm}>{arm}</li>)}</ol>
      )}
      <dl className="facts">
        <div><dt>What changes</dt><dd>{comparison.varied.join("; ")}</dd></div>
        <div><dt>Held fixed</dt><dd>{comparison.held_fixed.join("; ")}</dd></div>
        {done && <div><dt>What it shows</dt><dd>{comparison.isolated_change ? "The effect of this one change." : "Which full ad did better, not which single change caused it."}</dd></div>}
        {comparison.estimated_cost_usd !== undefined && (
          <div><dt>Cost</dt><dd>{usd(comparison.estimated_cost_usd * 100)}, with {usd((comparison.available_for_test_usd ?? 0) * 100)} available{comparison.fits_budget === false && ". Does not fit the budget"}</dd></div>
        )}
        {comparison.result_date && (
          <div><dt>Timing</dt><dd>Result {day(comparison.result_date)}{comparison.result_deadline && `, needed by ${day(comparison.result_deadline)}`}{comparison.fits_deadline === false && ". Too late for the deadline"}</dd></div>
        )}
        {comparison.decision_rule && <div><dt>Decision rule</dt><dd>{readable(comparison.decision_rule)}</dd></div>}
      </dl>
    </article>
  );
}

/** Briefs use only headings, bullets and bold, so a parser dependency is not needed. */
function Brief({ text }: { text: string }) {
  const inline = (line: string) => line.split(/\*\*(.+?)\*\*/).map((part, index) => (index % 2 ? <strong key={index}>{part}</strong> : part.replaceAll("`", "")));
  return (
    <div className="brief prose">
      {text.split("\n").slice(1).filter((line) => line.trim()).map((line, index) =>
        line.startsWith("#") ? <h3 key={index}>{line.replace(/^#+\s*/, "")}</h3> : <p key={index}>{inline(line.replace(/^\s*[-*]\s+/, ""))}</p>,
      )}
    </div>
  );
}

function Preview({ id, ad, onClose }: { id: string; ad: Ad; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (!dialog.current?.open) dialog.current?.showModal();
  }, []);
  return (
    <dialog ref={dialog} className="preview" aria-labelledby="preview-title" onClose={onClose} onClick={(event) => event.target === dialog.current && dialog.current.close()}>
      <div className="preview__body">
        <div className="preview__head">
          <h2 id="preview-title">{ad.brand} <span className="muted">{id}</span></h2>
          <button className="button button--icon" onClick={() => dialog.current?.close()} aria-label="Close"><Icon name="close" /></button>
        </div>
        {ad.media.length > 0 && (
          <div className="preview__media">
            {ad.media.map((media, index) =>
              media.kind === "video"
                ? <video key={media.url} src={media.url} controls playsInline preload="metadata" />
                : <img key={media.url} src={media.url} alt={`${ad.brand} creative ${id}, image ${index + 1}`} />,
            )}
          </div>
        )}
        <p className="prose">{ad.copy}</p>
        {ad.cta && <p className="muted">Button: <span className="ink">{ad.cta}</span></p>}
      </div>
    </dialog>
  );
}
