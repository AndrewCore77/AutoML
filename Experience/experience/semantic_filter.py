"""Embedding-only screening of HF paper titles and abstracts."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path


TOPICS = (
    "AutoML and automated machine learning", "hyperparameter optimization",
    "feature engineering", "tabular machine learning", "model ensembles",
    "time series forecasting", "deep learning", "loss functions and optimizers",
)
CORE_TOPICS = set(TOPICS[:5])

# Each item is deliberately written as a paper title and abstract, exactly like a candidate.
PROFILES = {
    TOPICS[0]: [
        ("Automated machine learning pipelines", "We automate data preprocessing, algorithm selection, hyperparameter search, validation and ensembling for predictive machine learning tasks."),
        ("Meta learning for AutoML", "A meta learning system transfers performance observations across datasets to recommend and configure predictive models without manual search."),
        ("Neural architecture search for prediction", "We optimize neural network architectures and training configurations automatically under a compute budget for supervised prediction."),
        ("Automated pipeline synthesis", "Our method searches combinations of feature transformations, estimators and validation strategies to produce accurate classification and regression pipelines."),
        ("Efficient AutoML under resource constraints", "We allocate computation across candidate machine learning pipelines using early stopping, adaptive evaluation and model selection."),
        ("Automated tabular learning systems", "An end to end AutoML framework trains, tunes, calibrates and ensembles models for structured data with little human intervention."),
    ],
    TOPICS[1]: [
        ("Bayesian hyperparameter optimization", "We select configurations of machine learning algorithms using a surrogate model and an acquisition function to improve validation performance efficiently."),
        ("Multi fidelity hyperparameter search", "Successive halving and adaptive resource allocation identify promising learning rates, regularization strengths and architectures with limited computation."),
        ("Population based training", "We jointly tune model hyperparameters and training schedules by exploiting successful configurations and exploring perturbations."),
        ("Black box optimization of ML models", "We optimize expensive validation objectives over mixed continuous and categorical hyperparameter spaces with sequential experiments."),
        ("Gradient based hyperparameter tuning", "We differentiate through training or validation to improve optimizer settings, regularization and model configuration."),
        ("Transfer learning for hyperparameter optimization", "Past tuning trials on related datasets warm start search and reduce the cost of finding high performing predictive models."),
        ("Hyperparameter optimization framework", "We present an open source software framework that automates hyperparameter optimization of machine learning algorithms using efficient search, pruning and distributed trials."),
    ],
    TOPICS[2]: [
        ("Automated feature generation", "We construct useful predictive variables from raw structured data using transformations, aggregation and interactions, then select features by validation performance."),
        ("Feature selection for supervised learning", "A method ranks, removes or combines input variables to improve predictive accuracy, robustness and efficiency on classification or regression."),
        ("Relational feature engineering", "We synthesize aggregation and temporal features across linked tables while avoiding target leakage in predictive modeling."),
        ("Representation learning for structured features", "We learn transferable numerical and categorical feature representations that improve downstream supervised prediction."),
        ("Feature interactions in tabular data", "We discover nonlinear crosses, discretization and high order interactions among columns for tree models and neural networks."),
        ("Leakage aware feature pipelines", "We develop reproducible preprocessing, imputation, encoding and feature construction procedures evaluated on held out data."),
    ],
    TOPICS[3]: [
        ("Tabular classification and regression", "We study predictive models for rows with numerical and categorical columns, comparing accuracy and generalization with boosted trees and neural networks."),
        ("Gradient boosted decision trees", "A scalable tree boosting algorithm learns nonlinear interactions in structured data for supervised classification and regression."),
        ("Neural networks for tabular data", "We design attention, embeddings or specialized layers for mixed numerical and categorical features in structured prediction tasks."),
        ("Foundation models for tables", "A pretrained model performs in context classification or regression on small tabular datasets with calibrated predictions."),
        ("Robust structured data prediction", "We handle missing values, class imbalance, heterogeneous columns and distribution shifts in practical tabular machine learning."),
        ("Tabular model benchmarking", "We evaluate supervised learning methods across diverse real world structured datasets with reliable validation and reproducible comparisons."),
    ],
    TOPICS[4]: [
        ("Predictive model ensembling", "We combine independently trained classifiers or regressors through averaging, stacking or blending to improve out of sample predictive accuracy."),
        ("Stacked generalization", "A meta learner combines cross validated predictions from diverse base models while preventing leakage from training targets."),
        ("Bagging and random forests", "Bootstrap aggregation reduces variance and improves generalization of decision trees for classification and regression."),
        ("Boosting ensembles", "Sequential weak predictive learners correct previous errors under a supervised loss to improve classification or regression performance."),
        ("Deep ensembles for uncertainty", "Multiple neural predictors trained with different initializations yield robust probabilities, uncertainty estimates and better predictive calibration."),
        ("Dynamic predictive ensembles", "We select or weight forecasting and supervised models according to validation performance, input features or changing data distributions."),
    ],
    TOPICS[5]: [
        ("Time series forecasting models", "We predict future observations from historical sequences and covariates, evaluating forecast accuracy over multiple horizons."),
        ("Probabilistic forecasting", "A predictive model estimates quantiles or distributions of future time series values with calibrated uncertainty."),
        ("Neural forecasting architectures", "We design recurrent, convolutional or transformer models for multivariate and univariate temporal prediction."),
        ("Foundation models for forecasting", "Pretraining across time series enables zero shot or few shot prediction on new datasets and forecast horizons."),
        ("Feature engineering for temporal prediction", "Lagged variables, seasonality, trend, exogenous signals and leakage safe validation improve forecast models."),
        ("Forecast ensembles and adaptation", "We combine or adapt temporal predictive models under distribution change, sparse history and limited computational resources."),
    ],
    TOPICS[6]: [
        ("General deep learning training methods", "We improve optimization, regularization, generalization or data efficiency of neural networks across supervised predictive tasks."),
        ("Transferable neural architectures", "A reusable network layer or architecture improves learning from structured inputs or sequences across multiple predictive benchmarks."),
        ("Self supervised representation learning", "We pretrain reusable representations that improve downstream classification, regression or forecasting with limited labels."),
        ("Efficient neural network training", "We reduce memory or computation needed for training predictive deep models without sacrificing accuracy."),
        ("Robust neural prediction", "We address overfitting, calibration, uncertainty and distribution shift for general supervised neural networks."),
        ("Neural sequence modeling", "A general sequence learning method improves predictive modeling of temporal or structured inputs beyond one narrow application domain."),
    ],
    TOPICS[7]: [
        ("Adaptive optimizers for machine learning", "We develop an optimizer that updates neural network parameters from gradients to improve convergence and generalization."),
        ("Loss functions for supervised prediction", "A differentiable training objective improves classification, regression, ranking or forecasting accuracy and calibration."),
        ("Learning rate schedules and weight decay", "We study parameter update rules, regularization and learning rate schedules for robust neural network training."),
        ("Sharpness aware optimization", "An optimizer favors flat solutions to improve generalization of predictive deep learning models."),
        ("Robust and imbalanced learning objectives", "A new loss handles outliers, class imbalance, label noise or uncertainty in supervised predictive tasks."),
        ("Efficient stochastic gradient methods", "We modify gradient estimation, momentum or adaptive scaling to train machine learning models with fewer steps or less memory."),
    ],
}

DEFAULT_THRESHOLDS = Path(__file__).with_name("classifier_thresholds.json")


def input_text(title, abstract):
    return f"Title: {title.strip()}\nAbstract: {abstract.strip()}"


def profile_texts():
    return [input_text(title, abstract) for topic in TOPICS for title, abstract in PROFILES[topic]]


def normalize(vector):
    norm = math.sqrt(sum(float(x) * float(x) for x in vector))
    if not norm or not math.isfinite(norm):
        raise ValueError("Invalid semantic classification vector")
    return [float(x) / norm for x in vector]


def scores(vector, profiles):
    vector = normalize(vector)
    if len(profiles) != sum(map(len, PROFILES.values())) or any(len(profile) != len(vector) for profile in profiles):
        raise ValueError("Classifier embeddings have incompatible dimensions")
    output = {}
    offset = 0
    for topic in TOPICS:
        count = len(PROFILES[topic])
        output[topic] = round(max(sum(a * b for a, b in zip(vector, profile))
                                  for profile in profiles[offset:offset + count]), 6)
        offset += count
    return output


def thresholds(path=None, model=None):
    calibration = json.loads(Path(path or DEFAULT_THRESHOLDS).read_text(encoding="utf-8"))
    if model and calibration.get("model") != model:
        raise ValueError(f"Classifier thresholds were calibrated for {calibration.get('model')!r}, not {model!r}")
    values = calibration["thresholds"]
    if set(values) != set(TOPICS) or any(type(value) not in (int, float) or not -1 <= value <= 1
                                          for value in values.values()):
        raise ValueError("Classifier thresholds must define all eight topics in [-1, 1]")
    return values


def version(model, values):
    payload = json.dumps(["semantic-embedding-v1", model, PROFILES, values], sort_keys=True)
    return "semantic-embedding-v1-" + hashlib.sha256(payload.encode()).hexdigest()[:12]


def decide(category_scores, values):
    topics = [topic for topic in TOPICS if category_scores[topic] >= values[topic]]
    margin = max((category_scores[topic] - values[topic] for topic in topics), default=0)
    return {"topics": topics, "relevant": bool(topics),
            "priority": (1000 if CORE_TOPICS.intersection(topics) else 0) + round(margin * 1000),
            "scores": category_scores}
