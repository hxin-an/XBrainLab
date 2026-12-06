# Use Python with the desktop

Use a Python script to import EEG, train a model and inspect its held-out results in the desktop. You can continue in the desktop window and export the resulting workflow as editable Python.

## Start with a reviewed import

In **Dataset**, use the import wizard to select the recordings and review their labels. At **Review and Import**, click **Save recipe**, choose the destination and finish the import. This is useful for a BIDS study with several subjects or for recordings that use external labels.

In the Python environment where XBrainLab is installed, save and run a file such as `inspect_eeg.py`. Replace the example path with your saved recipe.

```python
from XBrainLab import Session

def build_session():
    session = Session()
    session.load_recipe(r"D:\EEG\my_import.json", confirmed=True)
    session.filter(low_freq=1, high_freq=40)
    return session


if __name__ == "__main__":
    build_session().show_ui()
```

`show_ui()` opens the same study and returns when you close its window. The **Preprocess** panel shows the recording and the applied filter. Open **Resample** to change the sampling rate. Use a lower cutoff of 0 Hz or higher and an upper cutoff above it and below half the recording’s sampling rate. To resample to a positive rate in Python, call `session.resample(100)` before opening the window.

For a raw EEG recording you want to inspect without labels, use the following call inside `build_session()` in place of `load_recipe()`. An unlabeled import supports signal preprocessing. Epoch creation for supervised analysis requires reviewed labels.

```python
session.import_data(
    r"D:\EEG\recording_raw.fif",
    choices={"skip_labels": True},
    confirmed=True,
)
```

## Run a motor imagery workflow

This example uses a reviewed recipe with five subjects and two event names, `left` and `right`. Substitute your recipe, its exact reviewed event names, and a writable output directory.

```python
from pathlib import Path

from XBrainLab import Session


def build_session():
    session = Session()
    session.load_recipe(Path(r"D:\EEG\motor_imagery.json"), confirmed=True)
    session.filter(low_freq=1, high_freq=40)
    session.resample(rate=128)
    session.create_epochs(event_names=["left", "right"], start_s=0, end_s=3)

    session.split_data(
        training_mode="full_data",
        test_by="subject", test_ratio=0.20,
        validation_by="subject", validation_ratio=0.20,
    )
    session.train(
        model="EEGNet (XBrainLab)", epochs=1, device="cpu",
        batch_size=32, learning_rate=0.001, optimizer="Adam", seed=42,
        output_dir=Path(r"D:\EEG\training-results"),
    )
    print(session.evaluation_metrics(fold=1, run=1, split="test"))
    session.compute_saliency(methods=["Gradient", "Gradient * Input"])
    return session


if __name__ == "__main__":
    build_session().show_ui()
```

`full_data` builds one training plan across subjects. In this example, the two fractions use the original five subjects. Three subjects train the model, one supplies validation data and one supplies test data. `individual` builds a plan per subject. To split within each subject, use `test_by="trial"`. Omit both validation arguments to turn validation off.

`train()` waits for training to finish. One epoch is enough to walk through the interface. In **Evaluation**, select **Fold 1 → Run 1 → Test** to see the same per-class and macro precision, recall, F1 and support returned by `evaluation_metrics()`. Fold and Run use the numbers displayed in the desktop. In **Visualization**, select a computed method to inspect the held-out test data. Keep the session open to inspect saliency computed after training.

## Match a desktop operation to Python

| Desktop operation | In your session |
| --- | --- |
| Edit the recording table | `set_recording_metadata()`, `apply_filename_metadata()`, or `remove_recordings()` with zero-based recording indices for row operations. Replay reads the original inputs before applying edits. |
| Select channels or set electrode locations | `select_channels(["C3", "C4"])` keeps the selected order. `set_electrode_layout()` accepts channel names, electrode names and XYZ positions in metres. Use `restore_bids_layout()` to return to a prepared BIDS layout. Scripts that rely on automatically prepared positions call `wait_for_bids_layout()` before using them. |
| Filter and resample | `filter(low_freq=1, high_freq=40)`, `notch(frequency=50)`, or `filter(low_freq=1, high_freq=40, notch_freq=50)`. Use `resample(rate=128)` for the new sampling rate. |
| Re-reference and normalize | `rereference("average")` or `rereference(["M1", "M2"])`. Call `normalize("zscore")` or `normalize("minmax")` on raw recordings. Each epoch and channel is normalized independently when epochs are created. Use `reset_preprocess(confirmed=True)` to return to the loaded recordings after reviewing the derived data to be cleared. |
| Create epochs | Supply `event_names` or an explicit `event_codes` mapping, a time window in seconds and, optionally, `baseline`. A BIDS duration warning requires review of the current event selection and window. |
| Split data | For `test_by`, specify one of `test_ratio`, `test_count`, or `test_folds`. For optional `validation_by`, supply `validation_ratio` or `validation_count`. Counts are in the selected unit of trials, sessions, or subjects. |
| Select a model and set training options | `configure_training()` saves a model, its settings, or both. `start_training()` uses the saved choices. `train()` configures and runs in one call. Options include initial weights, optimizer parameters, checkpoints, class weights and early stopping. |
| Compute saliency | Pass `methods` to `compute_saliency()`. Use `method_params={"SmoothGrad": {"nt_samples": 20}}` with `methods=["SmoothGrad"]` to set a method-specific option. Use `configure_saliency()` to save parameters before training. |

When a BIDS epoch window needs fresh review, `create_epochs()` raises `ApplicationError`. In your Python caller, display the `message` in `error.diagnostics["confirmation_requirement"]`. After the user accepts it, repeat the same call with its `receipt` as `confirmation_receipt`. A receipt applies to the reviewed input, events and time window.

## Edit and run in the current window

Open **Python Script** beside **AI Assistant**. Edit **Current study**, or choose **Open Script…** to edit a local `.py` file. For example, change `high_freq=40` to `high_freq=30`, then click **Run**. Return to **Preprocess** to inspect the waveform and filter history. Saving is optional.

On Run, XBrainLab executes the file's top-level Python and calls `build_session()` in the background. Return a fresh `Session` from this function. Each Run starts from the script's inputs. Once it succeeds, the open window displays the resulting study. A failed script stays open at the reported line when one is available, and the desktop retains the previous data. Replacing downstream results requires confirmation. Training writes run files to the chosen output directory. Files written before a later script error remain on disk.

In an opened file, use `Path(__file__).parent` to locate recordings next to the script. If the desktop study changes during a run, save your draft and reopen Python Script against the current study.

Only run scripts you trust. They execute with your normal local Python permissions, including file access. Opening or editing a script does not execute it. Keep calls to `show_ui()` under the `__main__` guard for command-line use. Use **Save As…** before Run to keep your own functions, variables or comments. Reopening **Current study** generates fresh Python from the applied workflow.

On an empty desktop, the starter creates a blank session. Add a reviewed import or supported settings before applying it. Finish a pending desktop import review before running another script. The desktop waits for a running script before closing, so run scripts that require interactive input or unbounded waits in a separate Python process.

Scripts up to 1 MiB and 20,000 lines can be opened. Short scripts have syntax highlighting.

## Export and rerun

1. Click **Python Script** beside **AI Assistant**. In **Current study**, the script shows its input path followed by the analysis steps in `build_session()`. Studies loaded from a recipe use `load_recipe()` with the original recipe’s absolute path, including after you save a copy. For a directly imported recording, the import and preprocessing calls appear together. Longer file selections and label mappings appear below the workflow in `load_reviewed_recordings()`. In **Current study**, lists of three or more EEG or label files, including per-file label settings, start collapsed. Click the arrow to the left of a field to expand or collapse its list. Hover over the arrow to see the file count. Run and Export always use all its entries.
2. Click **Export…**, choose a folder and save the file as `study.py`.
3. Run `python study.py` in the XBrainLab environment. It reviews the files currently at the specified paths, applies the exported steps and opens a new window. If you start training twice, the script keeps both training calls in order. Saliency computed between them stays with the earlier results. A read-only query such as `print(session.evaluation_metrics())` appears only in the script you wrote.

Keep the `if __name__ == "__main__"` guard when saving a desktop script. It lets Windows start a background worker without reopening the window.

Export before closing the desktop window. Closing it releases the active import review. The EEG remains in your Python session, but exporting from a later window requires a fresh reviewed import. You can also reopen the exported script in a fresh process.

Keep the original recordings, external label files and any referenced import recipe available at their recorded paths. The script contains the import choices and processing instructions. It does not contain copies of the EEG samples. When the current analysis includes a step the exporter cannot reproduce, the preview explains the limitation and disables export.
