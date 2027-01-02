"use strict";

// Keep those variables in sync with the ones in the Django view
const UPLOAD_DESTINATION = "upload_destination";

// dcmjs gets the data of the file from here for each frame of a compressed image, and would copy
// the whole file each time. That blocks the page for seconds if there are many frames.
// Remove this when https://github.com/dcmjs-org/dcmjs/issues/710 is fixed.
Object.defineProperty(dcmjs.data.ReadBufferStream.prototype, "buffer", {
  get() {
    const [buffer, ...others] = this.view.buffers;
    const isWholeFile = others.length === 0 && buffer?.byteLength === this.size;
    return isWholeFile ? buffer : this.getBuffer();
  },
});

/**
 * Alpine.js component for the selective transfer job form.
 * @param {HTMLElement} formEl
 * @returns {object} Alpine data model
 */

function UploadJobForm(formEl) {
  return {
    isDropping: false,
    buttonVisible: false,
    stopUploadButtonVisible: false,
    fileCount: 0,
    droppedFiles: [],
    uploadResultText: "",
    stopUploadVar: false,
    pbVisible: false,
    uploadCompleteTextVisible: false,

    initUploadForm: function () {
      document.body.addEventListener("chooseFolder", (event) => {
        // @ts-ignore
        const { pseudonym, seed } = event.detail;
        this.chooseFolder(pseudonym, seed);
      });
      document.body.addEventListener("htmx:afterSwap", (event) => {
        // @ts-ignore
        if (event.detail.target.id === "myForm") {
          const pseudonymError = document.getElementById("id_pseudonym_error");
          const destinationError = document.getElementById(
            "id_destination_error"
          );
          if (pseudonymError || destinationError) {
            this.clearFiles();
          }
        }
      });
      const button = formEl.querySelector("button#uploadButton");
      this.stopUploadVar = false;
      this.stopUploadButtonVisible = false;
      this.fileCount = 0;
      // Add an event listener to the button
      button.addEventListener("click", function () {
        // Trigger the form submission when the button is clicked
        const myForm = formEl.querySelector("form#myForm");
        if (myForm instanceof HTMLFormElement) {
          htmx.trigger("#myForm", "submit");
        }
      });
    },

    initDestination: function (destEl) {
      this._updateIsDestinationFolder(destEl);
    },
    onDestinationChange: function (ev) {
      this._updateIsDestinationFolder(ev.target);
      // @ts-ignore
      updatePreferences("upload", {
        [UPLOAD_DESTINATION]: ev.target.value,
      });
    },

    _updateIsDestinationFolder: function (destEl) {
      const option = destEl.options[destEl.selectedIndex];
      this.isDestinationFolder = option.dataset.node_type === "folder";
    },

    getFiles: function () {
      const inputElement = formEl.querySelector("#fileselector");

      if (!(inputElement instanceof HTMLInputElement)) {
        throw new Error("inputElement must be an instance of HTMLInputElement");
      }

      if (inputElement.files.length > 0) {
        return inputElement.files;
      }

      return this.droppedFiles;
    },

    toggleUploadButtonVisibility: function () {
      // Check if files are selected
      const files = this.getFiles();
      this.buttonVisible = files.length > 0;
      this.fileCount = files.length;
      this.uploadCompleteTextVisible = false;
    },
    clearFiles: function () {
      const inputEl = formEl.querySelector("#fileselector");

      if (!(inputEl instanceof HTMLInputElement)) {
        throw new Error("inputEl must be an instance of HTMLInputElement");
      }
      inputEl.value = null;
      this.droppedFiles = [];
      this.toggleUploadButtonVisibility();
    },

    chooseFolder: function (pseudonym, seed) {
      const files = this.getFiles();
      this.loadFiles(files, pseudonym, seed);
    },

    loadFiles: async function (files, pseudonym, seed) {
      const destinationSelect = formEl.querySelector('[name="destination"]');

      if (!(destinationSelect instanceof HTMLSelectElement)) {
        throw new Error(
          "destinationSelect must be an instance of HTMLSelectElement"
        );
      }
      const selectedOption =
        destinationSelect.options[destinationSelect.selectedIndex];
      const nodeId = selectedOption.dataset.node_id;

      if (files.length === 0) {
        // @ts-ignore
        showToast("warning", "Sandbox", `No files selected.${files}`);
      } else {
        const dataset_length = files.length;
        let status = 0;
        let loadedFiles = 0;

        try {
          const checker = await this.isValidSeries(files);

          if (checker) {
            const anon = createUploadAnonymizer(seed, getAnonymizerRules());

            this.buttonVisible = false;
            this.stopUploadVar = false;

            const progBar = formEl.querySelector('[id="pb"]');
            if (!(progBar instanceof HTMLProgressElement)) {
              throw new Error(
                "progBar must be an instance of HTMLProgressElement"
              );
            }
            progBar.value = 0;
            this.pbVisible = true;
            for (const file of files) {
              const set = await file.arrayBuffer();
              // Anonymize data and write back to bufferstream
              const dicomData = dcmjs.data.DicomMessage.readFile(set, {
                ignoreErrors: true,
              });
              // dcmjs writes all text as UTF-8, but only corrects an existing character set
              if (!dicomData.dict["00080005"]?.Value?.[0]) {
                dicomData.upsertTag("00080005", "CS", ["ISO_IR 192"]);
              }
              await anon.anonymize(dicomData);
              dicomData.upsertTag("00100020", "LO", [pseudonym]); // replace PatientID
              dicomData.upsertTag("00100010", "PN", [
                { Alphabetic: pseudonym },
              ]); // replace PatientName
              const anonymized_set = await dicomData.write();

              this.stopUploadButtonVisible = true;
              if (this.stopUploadVar) {
                // Stop uploading if stop button is clicked
                break;
              }

              // Upload data to server
              status = await uploadData({
                dataset: anonymized_set,
                node_id: nodeId,
              });

              if (status == 200) {
                loadedFiles += 1;
                let currentPBValue = progBar.value;
                let newPBValue = (loadedFiles / dataset_length) * 100;
                if (newPBValue > currentPBValue) {
                  progBar.value = newPBValue;
                }
              } else {
                this.uploadResultText = "Upload Failed";
                this.pbVisible = false;
                this.uploadCompleteTextVisible = true;
                this.stopUploadButtonVisible = false;
                break;
              }
            }
            if (loadedFiles === dataset_length) {
              this.finishUploadComplete();
            } else {
              this.finishUploadIncomplete();
            }
          } else {
            this.uploadResultText = "Upload refused - Incorrect dataset";
            this.buttonVisible = false;
            this.uploadCompleteTextVisible = true;
          }
        } catch (e) {
          this.uploadResultText = "Upload Failed due to an Error";
          this.buttonVisible = false;
          this.uploadCompleteTextVisible = true;
          this.pbVisible = false;
          console.error(e);
        }
      }
    },

    finishUploadComplete: function () {
      this.uploadResultText = "Upload Successful!";
      this.stopUploadButtonVisible = false;
      this.pbVisible = false;
      this.uploadCompleteTextVisible = true;

      setTimeout(() => {
        this.uploadCompleteTextVisible = false;
        this.clearFiles();
      }, 5000);
    },

    stopUpload: function () {
      this.stopUploadVar = true;
      this.stopUploadButtonVisible = false;

      this.finishUploadIncomplete();
    },

    finishUploadIncomplete: function () {
      if (this.stopUploadVar) {
        this.uploadResultText = "Upload Cancelled";
      } else {
        this.uploadResultText = "Upload Failed";
      }
      this.stopUploadButtonVisible = false;
      this.pbVisible = false;
      this.uploadCompleteTextVisible = true;

      setTimeout(() => {
        this.uploadCompleteTextVisible = false;
        this.clearFiles();
      }, 5000);
    },

    traverseDirectory: async function (item, files) {
      if (item.isFile) {
        const file = await new Promise((resolve, reject) => {
          item.file(resolve, reject);
        });
        files.push(file);
      } else {
        const directoryReader = item.createReader();
        const items = await new Promise((resolve, reject) => {
          directoryReader.readEntries(resolve, reject);
        });

        for (let item of items) {
          await this.traverseDirectory(item, files);
        }
      }
    },

    handleDrop: async function (ev) {
      const files = [];
      this.uploadCompleteTextVisible = false;
      const items = ev.dataTransfer.items;

      for (const item of items) {
        const itemEntry = item.webkitGetAsEntry();
        if (itemEntry) {
          await this.traverseDirectory(itemEntry, files);
        }
      }

      this.fileCount = files.length;

      if (files.length > 0) {
        const inputElement = document.getElementById("fileselector");

        if (inputElement instanceof HTMLInputElement) {
          inputElement.value = null;
        }

        this.buttonVisible = true;
        this.droppedFiles = files;
      }
    },

    isValidSeries: async function (files) {
      const patientIDs = new Set();
      const patientBirthdates = new Set();
      const patientNames = new Set();

      for (const file of files) {
        let set = await file.arrayBuffer();

        const patIDTagNumber = "00100020";
        const patNameTagNumber = "00100010";
        const patBirthdateTagNumber = "00100030";
        const pixelDataTagNumber = "7FE00010";

        const dcm = dcmjs.data.DicomMessage.readFile(set, {
          ignoreErrors: true,
          // Not needed here, and by far the largest part of the file
          untilTag: pixelDataTagNumber,
        });

        // Empty IDs and birth dates, which dcmjs reads as elements without a value, count, too:
        // If all files have them, they are accepted, but not together with other ones.
        const patientID = dcm.dict[patIDTagNumber];
        if (patientID) {
          patientIDs.add(patientID.Value[0] ?? "");
        }

        const patientName = dcm.dict[patNameTagNumber]?.Value[0]?.Alphabetic;
        if (patientName != null) {
          patientNames.add(patientName);
        }

        const patientBirthdate = dcm.dict[patBirthdateTagNumber];
        if (patientBirthdate) {
          patientBirthdates.add(patientBirthdate.Value[0] ?? "");
        }
      }

      // Check if in a whole study are more than one PatientID, Name or Birthdate
      return (
        patientIDs.size === 1 &&
        patientNames.size === 1 &&
        patientBirthdates.size === 1
      );
    },
  };
}

const getAnonymizerRules = () =>
  JSON.parse(document.getElementById("anonymizer-rules").textContent);

const uploadData = async (data) => {
  const formData = new FormData();
  for (const key in data) {
    const blob = new Blob([data[key]]);
    formData.append(key, blob);
  }

  const url = `/upload/data-upload/${data.node_id}/`;

  const request = new Request(url, {
    method: "POST",
    headers: { "X-CSRFToken": window.public.csrf_token },
    mode: "same-origin", // Do not send CSRF token to another domain.
    body: formData,
  });

  return fetch(request)
    .then(async (response) => {
      const text = await response.text();

      return response.ok ? response.status : Promise.reject(new Error(text));
    })
    .catch((error) => {
      console.error(`Error: ${error.message || "Network error"}`);
      return 500;
    });
};
