"use strict";

// Keep those variables in sync with the ones in the Django view
const BATCH_TRANSFER_SOURCE = "batch_transfer_source";
const BATCH_TRANSFER_DESTINATION = "batch_transfer_destination";
const BATCH_TRANSFER_URGENT = "batch_transfer_urgent";
const BATCH_TRANSFER_SEND_FINISHED_MAIL = "batch_transfer_send_finished_mail";
const BATCH_TRANSFER_CONVERT_TO_NIFTI = "batch_transfer_convert_to_nifti";

function batchTransferJobForm() {
  return {
    isDestinationFolder: false,
    initDestination: function (destEl) {
      this._updateIsDestinationFolder(destEl);
    },
    onSourceChange: function (ev) {
      updatePreferences("batch-transfer", {
        [BATCH_TRANSFER_SOURCE]: ev.target.value,
      });
    },
    onDestinationChange: function (ev) {
      this._updateIsDestinationFolder(ev.target);
      updatePreferences("batch-transfer", {
        [BATCH_TRANSFER_DESTINATION]: ev.target.value,
      });
    },
    onUrgentChange: function (ev) {
      updatePreferences("batch-transfer", {
        [BATCH_TRANSFER_URGENT]: ev.target.checked,
      });
    },
    onSendFinishedMailChange: function (ev) {
      updatePreferences("batch-transfer", {
        [BATCH_TRANSFER_SEND_FINISHED_MAIL]: ev.target.checked,
      });
    },
    onConvertToNiftiChange: function (ev) {
      updatePreferences("batch-transfer", {
        [BATCH_TRANSFER_CONVERT_TO_NIFTI]: ev.target.checked,
      });
    },
    _updateIsDestinationFolder: function (destEl) {
      const option = destEl.options[destEl.selectedIndex];
      this.isDestinationFolder = option?.dataset.node_type === "folder";
    },
  };
}
