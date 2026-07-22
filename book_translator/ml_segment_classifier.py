from __future__ import annotations

import argparse
import json
from pathlib import Path

import joblib
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, classification_report, confusion_matrix, f1_score
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline


def train_and_evaluate(dataset_path: Path, model_path: Path, report_path: Path) -> dict[str, object]:
    rows = json.loads(dataset_path.read_text(encoding="utf-8"))
    texts = [row["text"] for row in rows]
    labels = [row["label"] for row in rows]
    x_train, x_test, y_train, y_test = train_test_split(
        texts, labels, test_size=0.25, random_state=2026, stratify=labels
    )
    model = Pipeline([
        ("tfidf", TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), min_df=1,
                                   sublinear_tf=True)),
        ("classifier", LogisticRegression(max_iter=1000, class_weight="balanced",
                                           random_state=2026)),
    ])
    model.fit(x_train, y_train)
    predicted = model.predict(x_test)
    accuracy = float(accuracy_score(y_test, predicted))
    macro_f1 = float(f1_score(y_test, predicted, average="macro"))
    report = {
        "dataset": dataset_path.name,
        "samples": len(rows),
        "train_samples": len(x_train),
        "test_samples": len(x_test),
        "model": "char-tfidf-logistic-regression-v1",
        "accuracy": accuracy,
        "macro_f1": macro_f1,
        "confusion_matrix_labels": ["math", "prose"],
        "confusion_matrix": confusion_matrix(
            y_test, predicted, labels=["math", "prose"]
        ).tolist(),
        "classification_report": classification_report(
            y_test, predicted, output_dict=True, zero_division=0
        ),
        "passed": accuracy >= 0.8 and macro_f1 >= 0.8,
        "governance": (
            "Candidate model only. It may produce review signals but cannot replace the "
            "deterministic math-asset release policy without a reviewed production dataset."
        ),
    }
    model_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, model_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Train/evaluate candidate prose-vs-math classifier")
    parser.add_argument("--dataset", type=Path, default=None)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    report = train_and_evaluate(
        (args.dataset or root / "evals" / "segment_classifier.json").resolve(),
        root / "outputs" / "segment-classifier.joblib",
        root / "outputs" / "segment-classifier-report.json",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
