# Frequently Asked Questions (FAQ)

This section addresses common questions

**Q: How does pseudonymization work in ADIT?**

A: ADIT uses the dicognito library to:

- **Remove identifying information** from DICOM headers
- **Replace patient names/IDs** with provided pseudonyms
- **Add trial information** if specified
- **Maintain consistency** across multiple studies for the same patient, if a salt is set (see the next question)

The DICOM Upload is an exception: it pseudonymizes the files in your browser with a different library (dicom-web-anonymizer), which treats dates and times differently (see below).

**Q: Does the same pseudonym always lead to the same pseudonymized data?**

A: Only if the administrator has set `PSEUDONYMIZATION_SALT`. Then everything that is pseudonymized with the same pseudonym in Selective Transfer, Batch Transfer, a direct study download or via the DICOMweb API gets the same replaced UIDs (Study, Series and SOP Instance UID etc.) and the same date shift. A study that is transferred again results in the same instances, and several studies of one patient fit together. Different pseudonyms lead to different replaced UIDs. The mapping is the same for all users and projects of an ADIT instance: anyone who can transfer with a given pseudonym gets the same replaced UIDs and the same date shift, and can thereby link or re-identify data that others pseudonymized with it. So use pseudonyms that are unique to your project and hard to guess. Without the salt (the default) the replaced UIDs and the date shift are different in every transfer task and every API request. Mass Transfer does not use this setting: each job has its own salt, unless you choose the pseudonyms of a previous job, a specific salt or random pseudonyms (see the [user guide](user-guide.md)).

**Q: What DICOM tags are anonymized?**

A: ADIT anonymizes standard identifying tags including:

- Patient Name, Patient ID, Patient Birth Date
- Referring Physician, Institution Name
- Accession Number, Admission ID, Service Episode ID
- Other tags according to DICOM anonymization profiles

Tags that name who issued an ID (e.g. Issuer of Admission ID) are removed, as they can name the hospital.

Private tags are removed, too, as vendors can store anything in them, including names and IDs. When data is transferred or downloaded from a server, only a few technical values are kept, without which the images can't be interpreted correctly:

- Siemens MR: b-value, b-matrix and gradient direction of diffusion images, number of images and slice times of a mosaic, bandwidth per pixel in phase encoding direction
- GE MR: b-value and gradient direction
- Philips MR: b-value and gradient direction, slope and intercept of the scaling
- United Imaging MR: b-value and gradient direction, number of images of a mosaic
- Philips PET: factors for the SUV and the activity concentration

The DICOM Upload removes all private tags. It does not change the Admission ID, the Service Episode ID and the tags with their issuers.

**Q: Why are values missing when I convert pseudonymized DICOM files to NIfTI myself?**

A: Conversion tools such as dcm2niix also read private tags that ADIT removes, above all the CSA headers of Siemens MR images. Without them, the phase encoding direction or the echo spacing can be missing, and the slice order can be reversed (together with the orientation in the header, so that the image is still correct). If you need these values, let ADIT do the conversion with the option **Convert to NIfTI**. It then uses all private tags for the conversion, but only stores the resulting files. This needs a folder as the destination. In a Selective Transfer, also leave the **Archive password** empty, as a protected archive always contains DICOM files.

**Q: Which dates are preserved during anonymization?**

A: When data is transferred or downloaded from a server, the following date/time tags are preserved to maintain clinical context:

- Study Date, Study Time
- Series Date, Series Time
- Acquisition Date/Time
- Content Date/Time
- Frame Reference Date/Time

The DICOM Upload does not preserve them. It shifts these dates backwards by about 2 months to 2 years, together with the birth date and all other dates, and the times can change by some hours. The offset is the same for all files that the same user uploads with the same pseudonym, as long as the administrator doesn't change `ANONYMIZATION_SEED`, so the intervals between their studies and series stay almost the same. Dates inside a DICOM sequence with several items are shifted by a multiple of the offset, which can be more than 2 years.

**Q: Does ADIT preserve patient age during anonymization?**

A: Only approximately when data is transferred or downloaded from a server. ADIT shifts the PatientBirthDate backwards by a random offset between 62 and 730 days, which is independent of the offset of the other shifted dates. An entry of a structured report that is coded as the birth date (DCM 121031) is shifted in the same way, or removed if it is stored as text. Other text of the report is not changed. ADIT keeps the study, series, acquisition, content and frame reference dates and times unchanged (see above) to preserve the clinical timeline. As a consequence, an age calculated from the anonymized birth date and the original study date is between 2 months and 2 years higher than the real age. A PatientAge tag in the header is not modified. If the exact age matters for your analysis, record it before the transfer (e.g. with a batch query).

The DICOM Upload shifts the birth date and the study date by the same offset, so an age calculated from them is correct to within a day.

**Q: Which DICOM protocols are supported for my server?**

A: To determine which DICOM protocols are supported by a server, consult the server's DICOM Conformance Statement.
