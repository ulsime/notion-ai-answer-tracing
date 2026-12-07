"""Answer agent: answers each complaint question from page_sections.csv only,
cites a retrieved section_id with a word-for-word quote, and traces every
question in Arize Phoenix.

Run:  python answer_agent.py
Needs: OPENROUTER_API_KEY in .env, and a local Phoenix server (phoenix serve).
"""
import csv
import json
import math
import os
import re
import sys
from collections import Counter

from dotenv import load_dotenv
from openai import OpenAI
from opentelemetry.trace import Status, StatusCode
from phoenix.otel import register

HERE = os.path.dirname(os.path.abspath(__file__))
SECTIONS_CSV = os.path.join(HERE, "page_sections.csv")
QUESTIONS_CSV = os.path.join(HERE, "AI Answer Complaint Questions (25 complaints).csv")
OUTPUT_CSV = os.path.join(HERE, "answers_output.csv")

NOT_FOUND = "not found in any page"
MODEL = os.getenv("ANSWER_MODEL", "anthropic/claude-sonnet-5.5")
TOP_K = 5
PHOENIX_URL = os.getenv("PHOENIX_URL", "http://localhost:6006")
PROJECT = os.getenv("PHOENIX_PROJECT", "notion-ai-answer-tracing")

STOP = set("a an the and or of to in on for is are was be by with as at it its this that "
           "from do does did can we our you your i my if what when who how which where why "
           "after before into any all not no".split())


# ---------- 1. Inspect the two CSV files ----------
def load_csv(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def inspect(name, rows):
    print(f"{name}: {len(rows)} rows, columns = {list(rows[0].keys())}")


# ---------- 2. Retrieval (BM25 over section_text) ----------
def tokens(text):
    return [t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in STOP]


class BM25:
    def __init__(self, docs, k1=1.5, b=0.75):
        self.docs = [tokens(d) for d in docs]
        self.avg = sum(map(len, self.docs)) / len(self.docs)
        df = Counter(t for d in self.docs for t in set(d))
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}
        self.tf = [Counter(d) for d in self.docs]
        self.k1, self.b = k1, b

    def scores(self, query):
        q = tokens(query)
        out = []
        for tf, d in zip(self.tf, self.docs):
            s = 0.0
            for t in q:
                if t in tf:
                    f = tf[t]
                    s += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * len(d) / self.avg))
            out.append(s)
        return out


# ---------- 3. Grounded answer ----------
SYSTEM = f"""You answer customer questions using ONLY the documentation sections given to you.
Rules:
- Use only facts stated in the sections. Never use outside knowledge, never guess.
- Cite exactly one section_id from the list you were given.
- "quote" must be copied word for word from that section's text (a contiguous span, same spelling and punctuation).
- If no section answers the question, set answer to "{NOT_FOUND}" and section_id and quote to "".
- If the sections only partly answer, answer only the part they support.
Reply with JSON only: {{"answer": "...", "section_id": "...", "quote": "..."}}"""


def ask_model(client, question, retrieved):
    context = "\n\n".join(f"[section_id: {s['section_id']} | page_id: {s['page_id']}]\n{s['section_text']}"
                          for s in retrieved)
    resp = client.chat.completions.create(
        model=MODEL,
        temperature=0,
        max_tokens=600,
        messages=[{"role": "system", "content": SYSTEM},
                  {"role": "user", "content": f"Sections:\n\n{context}\n\nQuestion: {question}"}],
    )
    raw = resp.choices[0].message.content.strip()
    m = re.search(r"\{.*\}", raw, re.S)
    return json.loads(m.group(0) if m else raw)


def norm(s):
    return re.sub(r"\s+", " ", s).strip()


def enforce_citation(result, retrieved):
    """Citation rule: section_id must be one we retrieved, quote must be word for word in it."""
    by_id = {s["section_id"]: s for s in retrieved}
    answer = (result.get("answer") or "").strip()
    sid = (result.get("section_id") or "").strip()
    quote = (result.get("quote") or "").strip()
    if answer.lower().strip(". ") == NOT_FOUND:
        return NOT_FOUND, "", "", "", "model: no supporting section"
    if sid not in by_id:
        return NOT_FOUND, "", "", "", f"rejected: cited {sid!r} was not retrieved"
    if not quote or norm(quote) not in norm(by_id[sid]["section_text"]):
        return NOT_FOUND, "", "", "", "rejected: quote not found word for word in cited section"
    return answer, by_id[sid]["page_id"], sid, quote, "ok"


def main():
    load_dotenv(os.path.join(HERE, ".env"))
    key = os.getenv("OPENROUTER_API_KEY", "")
    if not key or key == "paste-your-key-here":
        sys.exit("OPENROUTER_API_KEY is missing in .env")

    sections, questions = load_csv(SECTIONS_CSV), load_csv(QUESTIONS_CSV)
    inspect("page_sections.csv", sections)
    inspect("complaints CSV", questions)

    # Phoenix tracing: auto-instruments the OpenAI SDK; one parent span per question.
    tracer_provider = register(project_name=PROJECT, endpoint=f"{PHOENIX_URL}/v1/traces",
                               protocol="http/protobuf", auto_instrument=True, batch=True)
    tracer = tracer_provider.get_tracer("answer_agent")
    client = OpenAI(base_url="https://openrouter.ai/api/v1", api_key=key)
    bm25 = BM25([s["section_text"] for s in sections])

    results = []
    for q in questions:
        with tracer.start_as_current_span(f"answer {q['complaint_id']}") as span:
            trace_id = format(span.get_span_context().trace_id, "032x")
            span.set_attribute("openinference.span.kind", "CHAIN")
            span.set_attribute("input.value", q["question_text"])
            span.set_attribute("complaint_id", q["complaint_id"])

            sc = bm25.scores(q["question_text"])
            ranked = sorted(range(len(sections)), key=lambda i: -sc[i])
            retrieved = [sections[i] for i in ranked[:TOP_K] if sc[i] > 0]
            with tracer.start_as_current_span("retrieve") as rspan:
                rspan.set_attribute("openinference.span.kind", "RETRIEVER")
                rspan.set_attribute("input.value", q["question_text"])
                for n, i in enumerate(ranked[:len(retrieved)]):
                    rspan.set_attribute(f"retrieval.documents.{n}.document.id", sections[i]["section_id"])
                    rspan.set_attribute(f"retrieval.documents.{n}.document.score", sc[i])
                    rspan.set_attribute(f"retrieval.documents.{n}.document.content", sections[i]["section_text"])

            if not retrieved:
                answer, page_id, sid, quote, check = NOT_FOUND, "", "", "", "no section retrieved"
            else:
                try:
                    answer, page_id, sid, quote, check = enforce_citation(
                        ask_model(client, q["question_text"], retrieved), retrieved)
                except Exception as e:  # bad JSON or API error: fail closed
                    answer, page_id, sid, quote, check = "ERROR: not answered (see citation_check)", "", "", "", f"error: {e}"
                    span.set_status(Status(StatusCode.ERROR, str(e)))

            span.set_attribute("output.value", answer)
            span.set_attribute("cited.section_id", sid)
            span.set_attribute("citation_check", check)
            results.append({"complaint_id": q["complaint_id"], "answer": answer, "page_id": page_id,
                            "section_id": sid, "quote": quote, "citation_check": check,
                            "retrieved_section_ids": ";".join(s["section_id"] for s in retrieved),
                            "phoenix_trace_id": trace_id})
            print(f"{q['complaint_id']}: {sid or '-':9} {check}")

    tracer_provider.shutdown()  # flush batched spans

    with open(OUTPUT_CSV, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0].keys()), quoting=csv.QUOTE_MINIMAL)
        w.writeheader()
        w.writerows(results)

    cited = [r for r in results if r["section_id"]]
    errors = [r for r in results if r["citation_check"].startswith("error")]
    sample = (cited or results)[0]
    print("\n===== Summary =====")
    print(f"Questions: {len(results)}  |  cited: {len(cited)}  |  '{NOT_FOUND}': {len(results) - len(cited) - len(errors)}  |  errors: {len(errors)}")
    print(f"Output: {OUTPUT_CSV}")
    print(f"Phoenix UI (project '{PROJECT}'): {PHOENIX_URL}/redirects/projects/{PROJECT}")
    print(f"Sample trace: {sample['complaint_id']}  phoenix_trace_id = {sample['phoenix_trace_id']}")
    print(f"Open it directly: {PHOENIX_URL}/redirects/traces/{sample['phoenix_trace_id']}")
    print("Any other trace: replace the id at the end of that URL with a phoenix_trace_id from answers_output.csv.")


if __name__ == "__main__":
    main()
