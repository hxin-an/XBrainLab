# Use the Assistant

The optional Assistant can answer questions and request supported XBrainLab actions. It
runs a local Granite model by default. You can also connect to a workstation you control.

The Assistant is a second way to reach the same desktop workflow. It does not replace
the Dataset, Preprocess, Training, Evaluation, or Visualization controls.

## Enable the local runtime

Install the optional dependency group before launching XBrainLab:

```bash
poetry install --with llm
poetry run python run.py
```

Open **AI Assistant**. On first use, review the model size, cache location, and available
GPU/CPU resources before enabling or downloading the model. XBrainLab does not silently
switch to another model when the selected runtime is unavailable.

## Use a workstation

Use Workstation when a trusted Linux machine runs the model. XBrainLab still
handles EEG processing, retrieval, tool validation and confirmation on your desktop.
The server receives the model prompt, including your text, available actions,
workflow context and any retrieved examples. XBrainLab does not upload raw EEG
files. Avoid entering identifiers or confidential details in your messages.

1. On a new Windows desktop, run `.\setup-windows.cmd -Workstation` from the
   project folder to prepare local retrieval without downloading a generation model.
   An existing installation can switch modes in Settings.
2. Start the server as described in `workstation/README.md` in the source package.
   Wait for the server to finish loading. The desktop does not start it.
3. In a separate desktop terminal, open the tunnel and leave it running.
   Replace `user@workstation` with your SSH destination.

    ```bash
    ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8000:127.0.0.1:8000 user@workstation
    ```

4. In **Assistant Settings**, select **Workstation** under **Run model on**.
   Enter `http://127.0.0.1:8000/v1`. If your server requires an API key,
   enter it under **Advanced** before connecting. Re-enter it after disabling the
   Assistant or closing the app.
5. Choose **Connect**, select a model, then save or enable the Assistant.
   Use **Refresh** to update the list of available models.

**Stop** cancels the current request. **Reconnect** in Settings clears the
current conversation and reconnects to the saved workstation. Save a mode
change before using this action. **Disable Assistant** disconnects the desktop.
These controls leave the server running. If the connection fails, restore the
tunnel, choose **Reconnect** and resubmit the request yourself. To use a local
model again, select **Local** in Settings.

Other servers must support model discovery and OpenAI-compatible streaming chat
completions. Use HTTPS for a direct network connection. A model appearing in
the list does not establish its accuracy or ability to follow the tool format.

## What one message can do

For each message, the Assistant chooses one of two outcomes:

- reply with information or ask for a missing value; or
- propose one action that is available in the current workflow stage.

It does not run a multi-step pipeline from one message. After an action completes,
fails, is blocked, or is cancelled, send another message for the next action.

Examples:

- `What sampling rate is active?`
- `Resample the data to 250 Hz.`
- `Open channel selection.`
- `Start training.`

When a value is required, include it explicitly. The Assistant should ask rather than
inventing a path, frequency, label, file name, or setting.

## Confirmation and desktop dialogs

In **Assistant Settings**, choose **Action confirmation** and save your changes.
The setting applies to new requests. Replies never need approval.

| Mode | When the Assistant asks |
| --- | --- |
| **Always** | Before every action, including switching panels and opening dialogs. |
| **Standard** (default) | Before starting or stopping training, computing saliency, resetting preprocessing or clearing training history. |
| **Never** | No approval prompts, even for resets, clearing history or resource warnings. |

**Never** can start memory-intensive work or discard derived results immediately.
Blocking resource checks and workflow validation still apply. Manual desktop actions
keep their usual warnings.

Import, channel selection, montage, epoch, split, model, and training configuration use
the existing desktop dialogs. The Assistant can open the correct surface, but you make
the high-impact choices there. Opening a dialog is not completion; the Assistant waits
for the dialog or operation to finish.

The same rule applies to saliency: opening Visualization or starting the request is not
the final result. Wait for the matching computation to report completion or failure.

## Stop a request

Use the stop control in the Assistant when a response or operation should not continue.
Cancellation may take a moment while the model, dialog, or background operation reaches
a safe terminal state. Do not send a second action while the first one is still
stopping.

## Know the boundary

The model can select the wrong action or misunderstand a long conversation.
Backend capability checks, parameter checks, confirmation, and GUI handoffs reduce the
risk, but they do not make the Assistant an autonomous research decision maker.

Review labels, preprocessing choices, splits, training settings, metrics, and saliency
with the same care you would use without the Assistant.

If the runtime does not become ready or a message remains busy, see
[Assistant troubleshooting](troubleshooting.md#assistant-is-unavailable-or-stays-busy).
