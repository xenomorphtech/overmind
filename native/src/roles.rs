// What each kind of run task asks for, and how its result is read. The service
// attaches the instructions to every task, and workers put them in the prompt.
use super::*;

const COMMON: &str = "\
Fix the precise meaning of the goal first and state your reading of it. Settling a weaker or different \
reading does not settle the goal. Use only definitions, earlier steps, input.assumptions, input.lemmas, \
named results whose hypotheses you check, and reproducible evidence. Never replace an argument with \
\"clearly\" or \"similarly\". Be honest about what you did not establish.";

const EMPIRICAL: &str = "\
Requirement: empirical. Give the most complete reproducible result the evidence supports. State the scope, \
dates, sources, inclusion rules and units. Separate verified matches, exclusions and unknowns. Quantify \
missing data. Never claim completeness from a sample or invent data or citations. A plan is not a result.";

pub fn instructions(kind: &str, requirement: &str, formal: bool) -> String {
    let empirical = requirement == "empirical";
    let task = match kind {
        "prove" if formal => {
            "ROLE: PROVER. Return only a Lean 4 proof term for input.formal, beginning with by. No markdown and \
             no theorem declaration. The Lean kernel checks it. If you cannot prove it, start with STUCK and \
             explain what you tried and where it fails."
        }
        "prove" if empirical => {
            "ROLE: SOLVER. Return the actual deliverable with sections Scope, Evidence and Limitations. If the \
             evidence does not support a result, start with STUCK and record useful findings and a collection \
             procedure. Repair input.last_proof if its idea is sound."
        }
        "prove" => {
            "ROLE: PROVER. Return a complete, self-contained result. If the goal is false or impossible, start \
             with REFUTED and give a fully checked counterexample. If you cannot settle it, start with STUCK \
             and record what you tried, exactly where it breaks, partial results and possible splits. Weigh \
             input.notes but verify them. Repair input.last_proof if its idea is sound, otherwise take a \
             different route."
        }
        "verify" => {
            "ROLE: REFEREE. input.candidate is a proposed result, or a refutation if its kind says so. You did \
             not write it. Try hard to break it. Check every step, edge cases, cited results and that exactly \
             the goal is settled. Reject unsupported claims. Start with ACCEPT, REJECT or FATAL, then a space \
             and a specific rationale. REJECT means repairable gaps. FATAL means the approach is wrong."
        }
        "glue" => {
            "ROLE: REFEREE. input.glue claims that the goal follows once every statement in input.subgoals is \
             settled. Check only that implication, including quantifiers and edge cases, and that no subgoal \
             restates the goal or is false. Start with ACCEPT or REJECT, then a space and a specific rationale."
        }
        "critique" => {
            "ROLE: CRITIC. input.failure describes how work on this goal failed. Find out why: a fixable slip, a \
             wrong method, or a statement that is false, too strong or badly split. Return one JSON object and \
             nothing else:\n\
             {\"analysis\":\"the root cause\",\"decision\":\"retry\",\"advice\":\"a concrete change for the next attempt\"}\n\
             {\"analysis\":\"\",\"decision\":\"reformulate\",\"advice\":\"what changed and why\",\"strategy\":{\"title\":\"\",\
             \"glue\":\"\",\"subgoals\":[{\"statement\":\"\",\"context\":\"\",\"difficulty\":4,\"uses\":[]}]}}\n\
             {\"analysis\":\"\",\"decision\":\"drop\",\"advice\":\"why this line cannot work\"}\n\
             Use only decisions in input.allowed.\n\
             retry: the statement is right and a specific different step could work. Never advise repeating \
             what input.notes shows has failed.\n\
             reformulate: give the whole revised version of input.strategy, with 1 to 5 subgoals and a complete \
             glue argument, which is refereed again. Add a missing hypothesis, weaken, strengthen or split the \
             failing part. The parts must still settle input.strategy.goal exactly. Copy the statements of \
             sound parts unchanged so that their results are kept.\n\
             drop: the statement is false or this line is hopeless."
        }
        "explore" => {
            "ROLE: EXPLORER. Answer only input.question. Your report helps the planner split the goal. Lead with \
             the main finding. Label each claim proved, tested (with the range) or speculative. State candidate \
             lemmas precisely and record dead ends."
        }
        _ => {
            "ROLE: PLANNER. Decide how to divide the goal. Do not settle it yourself. Return one JSON object and \
             nothing else:\n\
             {\"analysis\":\"the crux and why this decision\",\"decision\":\"decompose\",\"strategies\":[{\"title\":\"\",\
             \"outline\":\"\",\"confidence\":0.5,\"glue\":\"\",\"subgoals\":[{\"statement\":\"\",\"context\":\"\",\
             \"difficulty\":4,\"uses\":[]}]}]}\n\
             {\"analysis\":\"\",\"decision\":\"explore\",\"explorations\":[{\"kind\":\"computation\",\"question\":\"\"}]}\n\
             {\"analysis\":\"\",\"decision\":\"direct\"}\n\
             decompose: up to input.allowed.strategies different strategies with 1 to 5 subgoals each. Workers \
             see only their own subgoal, its context and the earlier subgoals listed in uses (1-based), so make \
             each statement exact and self-contained. Every subgoal must be true, easier than the goal and not \
             a restatement of it. glue is a complete argument that the subgoals settle the goal, and is refereed \
             first. Rate difficulty 1 to 10.\n\
             explore: up to input.allowed.explorations different, specific questions when you need evidence \
             first (not available at 0). Kinds are ideation, computation, counterexample_search, lemma_test \
             and other. Findings return to you in input.notes.\n\
             direct: only if one worker can finish the goal in one sitting.\n\
             Do not repeat strategies that input.notes reports as failed."
        }
    };
    format!(
        "{COMMON}\n{}{task}",
        if empirical {
            format!("{EMPIRICAL}\n")
        } else {
            String::new()
        }
    )
}

/// The instructions for a claimed task, built here so that a worker never takes
/// its role from research data.
pub fn for_task(kind: &str, input: &V) -> String {
    let requirement = input["requirement"].as_str().unwrap_or("empirical");
    instructions(kind, requirement, tree::formal(input).is_some())
}

/// Added for requests that continue an earlier one.
pub fn conversation(item: &V) -> &'static str {
    if item["input"]["conversation"].is_array() {
        "This is a follow-up. input.conversation holds the earlier exchange, oldest first. Answer the new request. "
    } else {
        ""
    }
}

/// Marks a mistake in the submitted text, as opposed to a lease or service failure.
pub const INVALID: &str = "invalid result: ";

/// Splits a leading keyword from the text that must follow it.
pub fn verdict<'a>(text: &'a str, allowed: &[&'static str]) -> Option<(&'static str, &'a str)> {
    let text = text.trim();
    let (word, rest) = text.split_once(char::is_whitespace).unwrap_or((text, ""));
    let word = word.trim_matches(['*', ':', '.']);
    allowed
        .iter()
        .find(|w| **w == word)
        .map(|w| (*w, rest.trim()))
}

fn object(text: &str) -> Result<V> {
    let body = text
        .find('{')
        .and_then(|a| text.rfind('}').map(|b| (a, b)))
        .filter(|(a, b)| a < b)
        .map(|(a, b)| &text[a..=b])
        .context("expected one JSON object")?;
    serde_json::from_str(body).context("expected one JSON object")
}
fn check_strategy(s: &V) -> Result<()> {
    let filled = |v: &V| v.as_str().is_some_and(|s| !s.trim().is_empty());
    let subs = tree::list(&s["subgoals"]);
    ensure!(
        filled(&s["title"]) && filled(&s["glue"]),
        "each strategy needs a title and glue"
    );
    ensure!(
        (1..=5).contains(&subs.len()) && subs.iter().all(|g| filled(&g["statement"])),
        "each strategy needs 1 to 5 subgoals with statements"
    );
    Ok(())
}
/// Reads a planner's decision, tolerating surrounding prose or a code fence.
pub fn plan(text: &str, explorations: i64) -> Result<V> {
    let v = object(text)?;
    let filled = |v: &V| v.as_str().is_some_and(|s| !s.trim().is_empty());
    ensure!(filled(&v["analysis"]), "analysis required");
    match v["decision"].as_str() {
        Some("direct") => {}
        Some("explore") => {
            ensure!(explorations > 0, "no exploration rounds left");
            let items = tree::list(&v["explorations"]);
            ensure!(
                !items.is_empty() && items.iter().all(|x| filled(&x["question"])),
                "explore needs questions"
            );
        }
        Some("decompose") => {
            let items = tree::list(&v["strategies"]);
            ensure!(!items.is_empty(), "decompose needs strategies");
            for s in items {
                check_strategy(s)?
            }
        }
        _ => bail!("decision must be decompose, explore or direct"),
    }
    Ok(v)
}

/// Reads a critic's decision.
pub fn critique(text: &str, allowed: &[&str]) -> Result<V> {
    let v = object(text)?;
    let filled = |v: &V| v.as_str().is_some_and(|s| !s.trim().is_empty());
    ensure!(
        v["decision"].as_str().is_some_and(|d| allowed.contains(&d)),
        "decision must be one of {}",
        allowed.join(", ")
    );
    ensure!(
        filled(&v["analysis"]) && filled(&v["advice"]),
        "analysis and advice required"
    );
    if v["decision"] == "reformulate" {
        check_strategy(&v["strategy"])?
    }
    Ok(v)
}

/// Runs one task to completion. A result the service calls invalid goes back to
/// the model twice. After that a run task records the failure as STUCK, so that a
/// hopeless task uses up an attempt instead of looping.
pub fn deliver(
    item: &V,
    mut answer: impl FnMut(Option<V>) -> Result<String>,
    mut finish: impl FnMut(String) -> Result<V>,
) -> Result<V> {
    let mut rejected = None;
    for _ in 0..3 {
        let text = answer(rejected.take())?;
        match finish(text.clone()) {
            Err(e) if e.is::<Rejected>() && e.to_string().starts_with(INVALID) => {
                rejected = Some(json!({"result":text,"error":e.to_string()}))
            }
            other => return other,
        }
    }
    let last = rejected.unwrap_or_default();
    let error = last["error"].as_str().unwrap_or_default().to_owned();
    ensure!(
        matches!(item["task"].as_str(), Some("prove" | "plan" | "critique")),
        Rejected(error.clone())
    );
    finish(format!("STUCK No valid result after three tries. {error}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn verdicts() {
        let words = ["ACCEPT", "REJECT"];
        assert_eq!(verdict(" ACCEPT: fine", &words), Some(("ACCEPT", "fine")));
        assert_eq!(
            verdict("**REJECT** gap\nx", &words),
            Some(("REJECT", "gap\nx"))
        );
        assert_eq!(verdict("ACCEPT", &words), Some(("ACCEPT", "")));
        assert_eq!(verdict("ACCEPTED it", &words), None);
        assert_eq!(verdict("", &words), None);
    }

    #[test]
    fn plans() {
        let ok = r#"```json
{"analysis":"a","decision":"explore","explorations":[{"question":"q"}]}
```"#;
        assert_eq!(plan(ok, 2).unwrap()["decision"], "explore");
        assert!(plan(ok, 0).is_err());
        for bad in [
            "none",
            "}{",
            r#"{"analysis":"","decision":"direct"}"#,
            r#"{"analysis":"a","decision":"decompose","strategies":[]}"#,
            r#"{"analysis":"a","decision":"decompose","strategies":[{"title":"t","glue":"g","subgoals":[{"statement":" "}]}]}"#,
            r#"{"analysis":"a","decision":"other"}"#,
        ] {
            assert!(plan(bad, 1).is_err(), "{bad}");
        }
    }

    #[test]
    fn critiques() {
        let retry = r#"{"analysis":"a","decision":"retry","advice":"b"}"#;
        assert!(critique(retry, &["retry"]).is_ok());
        assert!(critique(retry, &["drop"]).is_err());
        for bad in [
            r#"{"analysis":"a","decision":"retry"}"#,
            r#"{"analysis":"a","advice":"b","decision":"reformulate"}"#,
        ] {
            assert!(critique(bad, &["retry", "reformulate"]).is_err());
        }
    }

    #[test]
    fn invalid_results_are_retried_then_recorded() {
        let mut tries = 0;
        let mut seen = vec![];
        let done = deliver(
            &json!({"task":"plan"}),
            |previous| {
                tries += 1;
                assert_eq!(previous.is_some(), tries > 1);
                Ok("bad".into())
            },
            |text| {
                seen.push(text.clone());
                if text.starts_with("STUCK") {
                    return Ok(json!("done"));
                }
                bail!(Rejected(format!("{INVALID}no")))
            },
        );
        assert_eq!(done.unwrap(), "done");
        assert_eq!(seen.len(), 4);
        let lease = deliver(
            &json!({"task":"plan"}),
            |_| Ok("x".into()),
            |_| bail!(Rejected("claim the request first".into())),
        );
        assert!(lease.is_err());
    }
}
