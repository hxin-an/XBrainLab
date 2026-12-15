"""Generate matplotlib figures from detached saliency render publications."""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

import numpy as np
from matplotlib import pyplot as plt
from matplotlib.figure import Figure

from XBrainLab.backend.application.saliency_render import SaliencyRenderData
from XBrainLab.backend.saliency.methods import has_saliency_data, saliency_class_token

from .saliency_semantics import mean_saliency_over_trials


@dataclass(frozen=True)
class SaliencyClassIdentity:
    """One unambiguous class binding between EEG metadata and saliency data."""

    saliency_key: object
    class_index: int
    event_code: object | None
    display_name: str


def _unique_items_by_token(
    items: Sequence[tuple[object, object]],
    *,
    value_index: int,
) -> dict[tuple[str, object], tuple[object, object]]:
    indexed: dict[tuple[str, object], tuple[object, object]] = {}
    duplicates: set[tuple[str, object]] = set()
    for item in items:
        token = saliency_class_token(item[value_index])
        if token in indexed:
            duplicates.add(token)
        else:
            indexed[token] = item
    for token in duplicates:
        indexed.pop(token, None)
    return indexed


def resolve_saliency_class_identities(
    saliency_store,
    label_items: Sequence[tuple[object, object]],
    *,
    expected_class_count: int | None = None,
) -> list[SaliencyClassIdentity]:
    """Resolve saliency classes using one explicit key schema.

    A complete ``0..N-1`` key set is treated as normalized model class indices.
    Ordered EEG labels may then be paired only when their count is exactly ``N``.
    Any other key set must match EEG event codes or class names one-to-one.  The
    resolver intentionally rejects partial and duplicate matches rather than
    guessing from a candidate order.
    """
    if isinstance(saliency_store, Mapping):
        saliency_keys = list(saliency_store)
    else:
        try:
            saliency_keys = list(range(len(saliency_store)))
        except TypeError:
            saliency_keys = []

    if expected_class_count is not None and len(saliency_keys) != expected_class_count:
        raise ValueError(
            f"Saliency expected {expected_class_count} classes but found "
            f"{len(saliency_keys)}."
        )

    key_by_token: dict[tuple[str, object], object] = {}
    for key in saliency_keys:
        token = saliency_class_token(key)
        if token in key_by_token:
            raise ValueError(
                "Saliency class keys are ambiguous after normalization: "
                f"{key_by_token[token]!r} and {key!r}."
            )
        key_by_token[token] = key

    labels = list(label_items)
    tokens = [saliency_class_token(index) for index in range(len(saliency_keys))]
    labels_by_code = _unique_items_by_token(labels, value_index=0)
    if key_by_token.keys() == set(tokens):
        # Normalized class indices must follow model order, even if a saved
        # mapping lists keys in a different order.
        if labels_by_code.keys() >= key_by_token.keys():
            ordered_labels = [labels_by_code[token] for token in tokens]
        elif len(labels) == len(tokens):
            ordered_labels = labels
        else:
            ordered_labels = [(None, str(index)) for index in range(len(tokens))]
    else:
        # Legacy stores retain insertion order and must use one schema throughout.
        tokens = list(key_by_token)
        lookup = labels_by_code
        if not key_by_token.keys() <= lookup.keys():
            lookup = _unique_items_by_token(labels, value_index=1)
        if labels and not key_by_token.keys() <= lookup.keys():
            available = ", ".join(map(str, saliency_keys)) or "none"
            raise ValueError(
                "Cannot establish a one-to-one class identity for saliency keys "
                f"{available}."
            )
        ordered_labels = (
            [lookup[token] for token in tokens]
            if labels
            else [(key, key) for key in saliency_keys]
        )

    identities = [
        SaliencyClassIdentity(
            saliency_key=key_by_token[tokens[class_index]],
            class_index=class_index,
            event_code=event_code,
            display_name=str(display_name),
        )
        for class_index, (event_code, display_name) in enumerate(ordered_labels)
    ]
    display_tokens = [saliency_class_token(item.display_name) for item in identities]
    if len(display_tokens) != len(set(display_tokens)):
        raise ValueError("Resolved saliency class names are not unique.")
    return identities


class Visualizer:
    """Base for figures rendered from application-validated, detached data.

    Attributes:
        render_data: Immutable renderer metadata and one saliency method store.
        figsize: figure size
        dpi: figure dpi
        fig: figure to plot on. If None, a new figure will be created

    """

    MIN_LABEL_NUMBER_FOR_MULTI_ROW = 2

    def __init__(
        self,
        render_data: SaliencyRenderData,
        figsize: tuple = (6.4, 4.8),
        dpi: int = 100,
        fig: Figure | None = None,
    ):
        """Initialise the visualizer.

        Args:
            render_data: Detached data published by the application boundary.
            figsize: Width and height of the figure in inches.
            dpi: Dots per inch for the figure.
            fig: Existing matplotlib ``Figure`` to draw on.  If ``None``, a new
                figure is created on each call to :meth:`get_plt`.

        """
        if not isinstance(render_data, SaliencyRenderData):
            raise TypeError("render_data must be a SaliencyRenderData")
        self.render_data = render_data
        self.figsize = figsize
        self.dpi = dpi
        self.fig = fig

    def _get_plt(self, *args, **kwargs):
        """Subclass hook that performs the actual plotting.

        Raises:
            NotImplementedError: Always; subclasses must override this method.

        """
        raise NotImplementedError

    def get_plt(self, *args, **kwargs):
        """Create (or clear) the figure and delegate to :meth:`_get_plt`.

        Args:
            *args: Positional arguments forwarded to :meth:`_get_plt`.
            **kwargs: Keyword arguments forwarded to :meth:`_get_plt`.

        Returns:
            matplotlib.figure.Figure: The rendered figure.

        """
        created_figure = self.fig is None
        if self.fig is None:
            self.fig = Figure(figsize=self.figsize, dpi=self.dpi)
        try:
            self.fig.clf()
            return self._get_plt(*args, **kwargs)
        except Exception:
            if created_figure and self.fig is not None:
                plt.close(self.fig)
                self.fig = None
            raise

    @property
    def _figure(self) -> Figure:
        if self.fig is None:
            raise RuntimeError("Visualizer figure was not initialized")
        return self.fig

    def _empty_plot(self) -> Figure:
        fig = self._figure
        ax = fig.gca()
        ax.text(0.5, 0.5, "No saliency data for this run.", ha="center")
        ax.set_axis_off()
        return fig

    def _trial_means(
        self, method: str, *, absolute: bool
    ) -> Iterator[tuple[object, str, np.ndarray]]:
        """Apply the magnitude option before averaging trials for either map."""
        for key, name, values in self.iter_saliency_by_label(method):
            yield key, name, mean_saliency_over_trials(values, absolute=absolute)

    def iter_saliency_by_label(
        self,
        saliency_name: str,
    ) -> list[tuple[object, str, np.ndarray]]:
        """Return available saliency arrays paired with display labels.

        Training results may be keyed by model class indices (``0..n-1``),
        original event codes (for example ``769``), or stringified keys after
        loading older records.  The visualizers should display what exists
        instead of assuming a zero-based range from the epoch label count.
        """
        saliency_store = self._saliency_store(saliency_name)
        identities = resolve_saliency_class_identities(
            saliency_store,
            self.render_data.class_map,
            expected_class_count=self.render_data.expected_class_count,
        )
        mapped: list[tuple[object, str, np.ndarray]] = []
        missing_labels: list[str] = []
        for identity in identities:
            saliency = saliency_store[identity.saliency_key]
            if not has_saliency_data(saliency):
                if self.render_data.selected_subject_id is None:
                    missing_labels.append(identity.display_name)
                continue
            mapped.append((identity.saliency_key, identity.display_name, saliency))
        if missing_labels:
            missing = ", ".join(missing_labels)
            raise ValueError(
                f"{saliency_name} is missing saliency for class(es): {missing}. "
                "Recompute saliency using an evaluation split that contains "
                "every trained class."
            )
        return mapped

    def _saliency_store(self, saliency_name: str):
        if saliency_name is None:
            raise ValueError("Saliency name not provided")
        if saliency_name != self.render_data.method:
            raise ValueError(
                f"Render publication contains {self.render_data.method}, "
                f"not {saliency_name}."
            )
        return self.render_data.saliency_by_class
