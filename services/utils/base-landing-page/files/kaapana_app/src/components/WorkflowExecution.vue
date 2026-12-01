<template>
  <v-card>
    <v-form v-model="valid" ref="executeWorkflow" lazy-validation>
      <v-card-title class="d-flex justify-space-between align-center">
        <div class="d-flex align-center">
          <v-icon color="primary" class="mr-2">mdi-sitemap-outline</v-icon>
          <h5>Run Workflow</h5>
        </div>
        <v-tooltip bottom>
          <template v-slot:activator="{ on, attrs }">
            <v-btn
              v-on="on"
              v-bind="attrs"
              @click="refreshClient()"
              small
              icon
              aria-label="Reload workflows and instances"
            >
              <v-icon color="primary">mdi-refresh</v-icon>
            </v-btn>
          </template>
          <span>Reload workflows and instances</span>
        </v-tooltip>
      </v-card-title>

      <v-divider></v-divider>

      <v-card-text>
        <!-- The three states the old spinner could not tell apart -->
        <div v-if="loadError" class="text-center py-8">
          <v-icon color="error" size="64">mdi-alert-circle</v-icon>
          <p class="mt-4 mb-4 text-body-1 error--text">{{ loadError }}</p>
          <v-btn color="primary" outlined @click="refreshClient()">Retry</v-btn>
        </div>

        <div v-else-if="loadingWorkflows" class="text-center py-8">
          <v-progress-circular indeterminate color="primary" size="64"></v-progress-circular>
          <p class="mt-4 text-body-1">Loading workflows…</p>
        </div>

        <div v-else-if="!available_dags.length" class="text-center py-8">
          <v-icon color="grey" size="64">mdi-tray-remove</v-icon>
          <p class="mt-4 mb-1 text-body-1">No workflows are available in this project.</p>
          <p class="text-body-2 grey--text">
            Ask a project administrator to make workflows available to this project.
          </p>
        </div>

        <v-row v-else>
          <!-- Left pane: pick a workflow -->
          <v-col v-if="showLeftPane" cols="12" :md="isDialog ? 12 : 4">
            <workflow-picker
              v-if="showPicker"
              ref="picker"
              :value="dag_id"
              :dags="available_dags"
              :compact="isDialog"
              @input="selectDag"
            ></workflow-picker>
            <template v-if="available_kaapana_instance_names.length > 1">
              <v-divider v-if="showPicker" class="my-3"></v-divider>
              <div class="text-caption grey--text mb-1">
                <v-icon small color="primary">mdi-home</v-icon>
                Local instance: {{ localKaapanaInstance }}
              </div>
              <v-select
                v-model="selected_kaapana_instance_names"
                :items="available_kaapana_instance_names"
                label="Runner instances"
                multiple
                chips
                dense
                hide-details
              ></v-select>
            </template>
          </v-col>

          <v-divider
            v-if="showLeftPane && !isDialog"
            vertical
            class="d-none d-md-block"
          ></v-divider>

          <!-- Right pane: configure and start -->
          <v-col cols="12" :md="showLeftPane && !isDialog ? 7 : 12">
            <div v-if="!dag_id" class="text-center py-8 grey--text">
              <v-icon size="64" color="grey">mdi-gesture-tap</v-icon>
              <p class="mt-4 text-body-1">Select a workflow to configure and start it.</p>
            </div>

            <template v-else>
              <div class="d-flex align-start mb-3">
                <div class="flex-grow-1">
                  <div class="text-caption grey--text">Run Workflow</div>
                  <div class="text-h6">{{ selectedMeta.title }}</div>
                  <div class="workflow-execution__dag-id grey--text">{{ dag_id }}</div>
                </div>
                <v-tooltip bottom v-if="documentationHref">
                  <template v-slot:activator="{ on, attrs }">
                    <v-btn
                      v-on="on"
                      v-bind="attrs"
                      icon
                      :href="documentationHref"
                      target="_blank"
                      aria-label="Open the workflow documentation"
                    >
                      <v-icon color="primary">mdi-book-open-variant</v-icon>
                    </v-btn>
                  </template>
                  <span>Open the workflow documentation</span>
                </v-tooltip>
              </div>

              <v-sheet
                v-if="selectedMeta.description"
                outlined
                rounded
                class="pa-3 mb-3 d-flex align-start"
              >
                <v-icon small color="grey" class="mr-2">mdi-information-outline</v-icon>
                <span class="text-body-2">{{ selectedMeta.description }}</span>
              </v-sheet>

              <v-alert v-if="!datasets_available" type="error" dense text class="mb-3">
                The selected runner instances have no common allowed datasets.
              </v-alert>

              <div v-else-if="loadingSchemas" class="text-center py-6">
                <v-progress-circular indeterminate color="primary"></v-progress-circular>
                <p class="mt-3 text-body-2">Loading workflow parameters…</p>
              </div>

              <template v-else>
                <div v-if="panels.length > 1" class="d-flex justify-end mb-1">
                  <v-btn x-small text @click="expandAll">Expand all</v-btn>
                  <v-btn x-small text @click="collapseAll">Collapse all</v-btn>
                </div>

                <v-expansion-panels v-model="expandedPanels" accordion multiple>
                  <v-expansion-panel
                    v-for="panel in panels"
                    :key="panel.key"
                    :ref="'panel-' + panel.key"
                  >
                    <v-expansion-panel-header>
                      <div class="d-flex align-center">
                        <v-icon small color="primary" class="mr-2">{{ panel.icon }}</v-icon>
                        <span>{{ panel.title }}</span>
                        <v-chip v-if="panel.count" x-small outlined color="primary" class="ml-2">
                          {{ panel.count }}
                        </v-chip>
                      </div>
                    </v-expansion-panel-header>
                    <!-- eager: VJSF copies the schema defaults into formData when it
                         mounts, so a panel left collapsed would submit an empty form
                         (no sub-tasks, no thread counts) instead of the DAG's defaults. -->
                    <v-expansion-panel-content eager>
                      <!-- Parameter forms, still rendered by VJSF from the DAG's schema -->
                      <v-jsf
                        v-if="panel.kind === 'schema'"
                        v-model="formData[panel.key]"
                        :schema="schemas[panel.key]"
                        required="required"
                      ></v-jsf>

                      <v-treeview
                        v-else-if="panel.kind === 'files'"
                        v-model="selectedItems"
                        :items="treeItems"
                        item-key="path"
                        selectable
                        activatable
                        open-on-click
                        :load-children="fetchChildren"
                      >
                        <template v-slot:prepend="{ item, open }">
                          <v-icon v-if="!item.file">
                            {{ open ? "mdi-folder-open" : "mdi-folder" }}
                          </v-icon>
                          <v-icon v-else>mdi-file-document-outline</v-icon>
                        </template>
                        <template v-slot:label="{ item }">
                          <span class="text-wrap">{{ item.name }}</span>
                        </template>
                      </v-treeview>

                      <template v-else-if="panel.kind === 'remote'">
                        <v-select
                          v-model="selected_remote_instances_w_external_dag_available"
                          :items="remote_instances_w_external_dag_available"
                          label="External instance names"
                          hint="On which remote nodes do you want to execute the workflow?"
                          persistent-hint
                          multiple
                          chips
                        ></v-select>
                        <div
                          v-for="(schema, name) in external_schemas"
                          :key="'external-' + name"
                          class="mt-3"
                        >
                          <v-jsf
                            v-model="formData['external_schema_' + name]"
                            :schema="schema"
                            required="required"
                          ></v-jsf>
                        </div>
                      </template>

                      <v-text-field
                        v-else-if="panel.kind === 'advanced'"
                        v-model="workflow_name"
                        label="Run label"
                        :placeholder="dag_id"
                        persistent-placeholder
                        hint="Shown in the workflow list. The platform appends a unique suffix."
                        persistent-hint
                      ></v-text-field>
                    </v-expansion-panel-content>
                  </v-expansion-panel>
                </v-expansion-panels>

                <p v-if="!hasParameters" class="text-body-2 grey--text text-center my-4">
                  This workflow has no configurable parameters.
                </p>

                <!-- Replaces the unlabeled envelope: what will actually be submitted -->
                <v-expansion-panels v-model="reviewPanel" accordion class="mt-3">
                  <v-expansion-panel>
                    <v-expansion-panel-header>
                      <div class="d-flex align-center">
                        <v-icon small color="primary" class="mr-2">mdi-clipboard-check-outline</v-icon>
                        <span>Review</span>
                        <span class="ml-2 text-caption grey--text">{{ reviewSummary }}</span>
                      </div>
                    </v-expansion-panel-header>
                    <v-expansion-panel-content>
                      <div v-for="row in reviewRows" :key="row.label" class="d-flex py-1">
                        <span class="text-body-2 grey--text workflow-execution__review-label">
                          {{ row.label }}
                        </span>
                        <span class="text-body-2">{{ row.value }}</span>
                      </div>
                      <div
                        v-for="section in reviewSections"
                        :key="section.title"
                        class="mt-3"
                      >
                        <div class="text-caption text-uppercase grey--text">{{ section.title }}</div>
                        <div v-for="row in section.rows" :key="row.label" class="d-flex py-1">
                          <span class="text-body-2 grey--text workflow-execution__review-label">
                            {{ row.label }}
                          </span>
                          <span class="text-body-2">{{ row.value }}</span>
                        </div>
                      </div>
                    </v-expansion-panel-content>
                  </v-expansion-panel>
                </v-expansion-panels>
              </template>
            </template>
          </v-col>
        </v-row>
      </v-card-text>

      <template v-if="dag_id && !loadError">
        <v-divider></v-divider>
        <v-card-actions>
          <v-spacer></v-spacer>
          <v-btn text :disabled="submitting" @click="isDialog ? cancel() : clearForm()">
            {{ isDialog ? "Cancel" : "Clear" }}
          </v-btn>
          <v-btn
            color="primary"
            depressed
            :loading="submitting"
            :disabled="submitting || loadingSchemas"
            @click="submissionValidator()"
          >
            <v-icon left>mdi-play</v-icon>
            Run Workflow
          </v-btn>
        </v-card-actions>
      </template>
    </v-form>
  </v-card>
</template>
<script>
import { mapGetters } from "vuex";
import kaapanaApiService from "@/common/kaapanaApi.service";
import WorkflowPicker from "@/components/WorkflowPicker.vue";
import { workflowMeta } from "@/static/workflowCatalog";
import VJsf from "@koumoul/vjsf/lib/VJsf.js";
import "@koumoul/vjsf/lib/VJsf.css";
import "@koumoul/vjsf/lib/deps/third-party.js";

// Headings for the schema sections the workflow backend delivers. Anything not
// listed here is still rendered, under a title derived from its key.
const SCHEMA_PANELS = {
  data_form: { title: "Data", icon: "mdi-database" },
  workflow_form: { title: "Parameters", icon: "mdi-cog" },
  federated_form: { title: "Federated", icon: "mdi-lan-connect" },
  backend_form: { title: "Backend", icon: "mdi-server" },
};

export default {
  name: "WorkflowExecution",
  components: {
    VJsf,
    WorkflowPicker,
  },
  data() {
    return this.initialState();
  },
  props: {
    isDialog: {
      type: Boolean,
      default: false,
    },
    identifiers: {
      type: Array,
      default: () => [],
    },
    onlyLocal: {
      type: Boolean,
      default: false,
    },
    kind_of_dags: {
      type: String,
      default: "all",
    },
    validDags: {
      type: Array,
      default: () => [],
    },
  },
  created() { },
  mounted() {
    this.refreshClient();
    this.loadWorkflowSettings();
  },
  watch: {
    // watcher for instances
    available_kaapana_instance_names(value) {
      this.selected_kaapana_instance_names = [value[0]];
    },
    selected_kaapana_instance_names(value) {
      if (value.length === 0) {
        this.selected_kaapana_instance_names = [
          this.available_kaapana_instance_names[0],
        ];
      }
      this.getUiFormSchemas();
      this.getDags();
      // reset dag_id and external_dag_id if instance changes
      this.dag_id = null;
      this.external_dag_id = null;
    },
    selected_remote_instances_w_external_dag_available() {
      // this.resetExternalFormData()
      if (this.selected_remote_instances_w_external_dag_available.length) {
        this.getExternalUiFormSchemas();
      }
    },
    available_dags(dagsList) {
      if (dagsList.length == 1 && this.schemas_dict.hasOwnProperty(dagsList[0])) {
        this.dag_id = dagsList[0];
      }
    },
    schemas_dict(newDict) {
      if (
        this.available_dags.length == 1 &&
        newDict.hasOwnProperty(this.available_dags[0]) &&
        this.dag_id !== this.available_dags[0]
      ) {
        this.dag_id = this.available_dags[0];
      } else if (this.dag_id !== null) {
        // The workflow was picked before its form had loaded.
        this.applyDagSchemas();
      }
    },
    dag_id: "applyDagSchemas",
    external_dag_id() {
      this.external_schemas = {};
      if (this.external_dag_id != null) {
        this.getKaapanaInstancesWithExternalDagAvailable();
      } else {
        this.remote_instances_w_external_dag_available = [];
      }
      Object.entries(this.formData).forEach(([key, value]) => {
        if (
          key.startsWith("external_schema_") &&
          key != "external_schema_federated_form"
        ) {
          console.log(`Deleting ${key}: ${value}`);
          delete this.formData[key];
        }
      });
    },
    validDags(dags, olddags) {
      if (dags.length != olddags.length) {
        this.getDags();
      }
    },
  },
  computed: {
    ...mapGetters(["currentUser", "isAuthenticated"]),
    formDataFormatted() {
      return this.formatFormData(this.formData);
    },
    // True while neither the instance nor the dag request has come back yet.
    loadingWorkflows() {
      return this.loadingDags;
    },
    // The picker only earns its space when there is something to choose from.
    showPicker() {
      return this.available_dags.length > 1;
    },
    showLeftPane() {
      return this.showPicker || this.available_kaapana_instance_names.length > 1;
    },
    selectedMeta() {
      return workflowMeta(this.dag_id || "");
    },
    documentationHref() {
      const documentation = this.schemas["documentation_form"];
      if (!documentation || !documentation.path) {
        return null;
      }
      return this.getHref("/docs/" + documentation.path);
    },
    // One entry per section of the form, in the order they are drawn. The
    // indices double as the v-model of the expansion panels, so the special
    // sections live in the same list as the schema ones.
    panels() {
      const panels = [];
      Object.keys(this.schemas).forEach((name) => {
        if (name === "documentation_form") {
          return;
        }
        const known = SCHEMA_PANELS[name];
        panels.push({
          key: name,
          kind: "schema",
          title: known ? known.title : this.humanizeFormName(name),
          icon: known ? known.icon : "mdi-cog",
          count: this.visiblePropertyCount(this.schemas[name]),
        });
      });
      if (this.hasBackendField) {
        panels.push({ key: "__files__", kind: "files", title: "Files", icon: "mdi-file-tree", count: 0 });
      }
      if (this.remote_instances_w_external_dag_available.length) {
        panels.push({ key: "__remote__", kind: "remote", title: "Remote execution", icon: "mdi-lan", count: 0 });
      }
      panels.push({ key: "__advanced__", kind: "advanced", title: "Advanced", icon: "mdi-tune", count: 0 });
      return panels;
    },
    hasParameters() {
      return this.panels.some(
        (panel) =>
          (panel.kind === "schema" && panel.count > 0) ||
          panel.kind === "files" ||
          panel.kind === "remote"
      );
    },
    // What the run will be applied to, as one line for the collapsed Review header.
    dataSummary() {
      if (this.identifiers.length > 0) {
        return `${this.identifiers.length} selected series`;
      }
      return this.datasetSummary();
    },
    reviewSummary() {
      const parts = [this.dataSummary, this.selected_kaapana_instance_names.join(", ")];
      return parts.filter((part) => !!part).join(" · ");
    },
    reviewRows() {
      const rows = [
        { label: "Workflow", value: `${this.selectedMeta.title} (${this.dag_id})` },
        { label: "Run label", value: this.workflow_name },
        { label: "Runner instances", value: this.selected_kaapana_instance_names.join(", ") },
      ];
      if (this.dataSummary) {
        rows.push({ label: "Data", value: this.dataSummary });
      }
      if (this.selected_remote_instances_w_external_dag_available.length) {
        rows.push({
          label: "Remote instances",
          value: this.selected_remote_instances_w_external_dag_available.join(", "),
        });
      }
      return rows;
    },
    // The payload that would be posted, as readable rows instead of raw JSON.
    reviewSections() {
      const sections = [];
      Object.entries(this.formDataFormatted).forEach(([formName, formValue]) => {
        if (!formValue || typeof formValue !== "object" || Array.isArray(formValue)) {
          return;
        }
        const rows = Object.entries(formValue)
          .map(([key, value]) => ({
            label: this.fieldTitle(key),
            value: this.formatReviewValue(key, value),
          }))
          .filter((row) => row.value !== "");
        if (rows.length) {
          sections.push({ title: this.humanizeFormName(formName), rows });
        }
      });
      return sections;
    },
  },
  methods: {
    initialState() {
      return {
        // UI stuff
        valid: false,
        submitting: false,
        loadingDags: true,
        loadingSchemas: false,
        loadError: null,
        expandedPanels: [],
        reviewPanel: undefined,
        // instances
        localKaapanaInstance: {},
        available_kaapana_instance_names: [],
        selected_kaapana_instance_names: [],
        selected_remote_instances_w_external_dag_available: [],
        remote_instances_w_external_dag_available: [],
        // DAGs
        dag_id: null,
        available_dags: [],
        external_dag_id: null,
        // form stuff
        formData: {},
        schemas: {},
        schemas_dict: {},
        external_schemas: {},
        // validation stuff
        form_requiredFields: [],
        // other stuff
        workflow_name: null, // or to ''
        federated_data: false,
        datasets_available: true,
        workflowsSettings: {},
        hasBackendField: false,
        backendRoute: null,
        treeItems: [],
        selectedItems: [],
      };
    },
    getHref(link) {
      return link.match(/^:(\d+)(.*)/)
        ? "http://" + window.location.hostname + link
        : link;
    },
    reset() {
      Object.assign(this.$data, this.initialState());
      this.refreshClient();
      this.loadWorkflowSettings();
    },
    refreshClient() {
      this.loadError = null;
      this.loadingDags = true;
      this.getKaapanaInstances();
    },
    loadWorkflowSettings() {
      const settings = JSON.parse(localStorage["settings"]);
      if (settings.hasOwnProperty('workflows')) {
        this.workflowsSettings = settings['workflows'];
      }
    },
    clearForm() {
      // Clearing has to undo everything the user touched, not only the dag:
      // the file tree and the runner instances survived the old reset.
      this.selectedItems = [];
      this.treeItems = [];
      this.selected_remote_instances_w_external_dag_available = [];
      if (this.$refs.picker) {
        this.$refs.picker.clearQuery();
      }
      this.dag_id = null;
    },
    cancel() {
      this.$emit("cancel");
      this.reset();
    },
    selectDag(dagId) {
      this.dag_id = dagId;
    },
    /**
     * Builds the form of the picked workflow from schemas_dict. A workflow can be
     * picked before /get-ui-form-schemas has answered; the form then waits behind
     * the "Loading workflow parameters…" spinner until the schemas_dict watcher
     * calls this again.
     */
    applyDagSchemas() {
      const value = this.dag_id;
      this.formData = {};
      if (value !== null && this.schemas_dict.hasOwnProperty(value)) {
        this.workflow_name = value;
        // not directly set to this.schemas to avoid rerendering of components
        // copied to avoid changing the original schemas
        let schemas = JSON.parse(JSON.stringify(this.schemas_dict[value]));
        if (this.identifiers.length > 0) {
          delete schemas["data_form"];
        }
        if (schemas["backend_form"]){
          // if there is a include-dataset (True) in the backend_form the data_form is kept
          if (!schemas.backend_form['include-dataset']) {
              delete schemas.data_form;
          }
          this.hasBackendField = true;
          this.backendRoute = schemas.backend_form['backend-route']
          this.getBackendRootItems();

        }
        else {
          this.hasBackendField = false;
        }

        this.form_requiredFields = this.findRequiredFields(schemas);
        if ("external_schemas" in schemas) {
          this.external_dag_id = schemas["external_schemas"];
          delete schemas.external_schemas;
        } else {
          this.external_dag_id = null;
        }
        this.schemas = JSON.parse(JSON.stringify(schemas));
      } else {
        this.schemas = {};
        this.external_dag_id = null;
      }
      this.datasets_available = true;
      this.processDefaultsFromSettings(this.schemas);
      this.markRequiredFields();
      this.seedFormData();

      if (this.schemas["data_form"] !== null && this.schemas["data_form"] !== undefined) {
        Object.entries(this.schemas["data_form"]).forEach(([key, value]) => {
          if (key.startsWith("__empty__")) {
            this.datasets_available = false;
            this.$notify({
              type: "error",
              title: "The selected runner instances have no common allowed datasets!",
            });
          }
        });
      }
      // functions have to be called after the schemas are set
      this.openDefaultPanels();
    },
    // methods for form rendering
    formatFormData(formData) {
      // Only necessary because vjsf does not allow to have same keys in selection form with dependencies
      let formDataFormatted = {};
      Object.entries(formData).forEach(([form_key, form_value]) => {
        if (form_key == "workflow_form") {
          formDataFormatted[form_key] = {};
          Object.entries(form_value).forEach(([key, value]) => {
            formDataFormatted[form_key][key.split("#")[0]] = value;
          });
        } else {
          formDataFormatted[form_key] = form_value;
        }
      });
      return formDataFormatted;
    },
    /**
     * Appends a star to the label of every property the schema marks required,
     * so a missing value is visible while filling the form instead of only
     * after pressing Run. VJSF renders `title` as the field label.
     */
    markRequiredFields() {
      Object.keys(this.schemas).forEach((formName) => {
        const form = this.schemas[formName];
        if (!form || !form.properties) {
          return;
        }
        const requiredList = Array.isArray(form.required) ? form.required : [];
        Object.keys(form.properties).forEach((key) => {
          const property = form.properties[key];
          if (
            property &&
            (property.required === true || requiredList.indexOf(key) !== -1) &&
            property.title &&
            property.title.slice(-2) !== " *"
          ) {
            property.title = property.title + " *";
          }
        });
      });
    },
    /**
     * Gives formData a key per form before the panels are drawn. Panels render
     * lazily, and a key a VJSF form adds to formData after the fact would not be
     * reactive in Vue 2, so the review section would not see it.
     */
    seedFormData() {
      const seeded = {};
      Object.keys(this.schemas).forEach((name) => {
        if (name !== "documentation_form") {
          seeded[name] = this.formData[name] || {};
        }
      });
      this.formData = seeded;
    },
    humanizeFormName(name) {
      return name
        .replace(/_form$/, "")
        .split(/[-_]/)
        .filter((part) => part.length > 0)
        .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
        .join(" ");
    },
    /** Fields hidden through the user settings must not be counted as content. */
    visiblePropertyCount(schema) {
      const properties = schema && schema.properties ? schema.properties : {};
      return Object.keys(properties).filter((key) => {
        const property = properties[key] || {};
        const style = property["x-style"] ? String(property["x-style"]) : "";
        return style.indexOf("display: none") === -1;
      }).length;
    },
    /** Label a user saw for a schema property, used in messages and the review. */
    fieldTitle(propertyName) {
      let title = null;
      Object.keys(this.schemas).forEach((formName) => {
        const form = this.schemas[formName];
        if (!title && form && form.properties && form.properties[propertyName]) {
          title = form.properties[propertyName].title;
        }
      });
      if (!title) {
        return propertyName;
      }
      return title.replace(/ \*$/, "");
    },
    /** Name and size of the chosen dataset, as the backend titled its option. */
    datasetSummary() {
      const dataForm = this.formData["data_form"];
      const schema = this.schemas["data_form"];
      if (!dataForm || !dataForm.dataset_name || !schema) {
        return "";
      }
      const selected = dataForm.dataset_name;
      const options =
        schema.properties && schema.properties.dataset_name
          ? schema.properties.dataset_name.oneOf || []
          : [];
      const match = options.find(
        (option) => JSON.stringify(option.const) === JSON.stringify(selected)
      );
      if (match) {
        return match.title;
      }
      return typeof selected === "object" ? selected.name : String(selected);
    },
    formatReviewValue(key, value) {
      if (value === null || value === undefined || value === "") {
        return "";
      }
      if (key === "dataset_name") {
        return this.datasetSummary();
      }
      if (Array.isArray(value)) {
        return value.length ? value.join(", ") : "";
      }
      if (typeof value === "object") {
        return value.name ? value.name : JSON.stringify(value);
      }
      return String(value);
    },
    expandAll() {
      this.expandedPanels = this.panels.map((panel, index) => index);
    },
    collapseAll() {
      this.expandedPanels = [];
    },
    panelHasRequired(formName) {
      return this.form_requiredFields.some(
        (field) => field.indexOf(formName + ".") === 0
      );
    },
    /** Opens the sections that need input; the rest starts collapsed. */
    openDefaultPanels() {
      this.$nextTick(() => {
        const indices = [];
        this.panels.forEach((panel, index) => {
          if (panel.kind !== "schema") {
            return;
          }
          if (panel.key === "data_form" || this.panelHasRequired(panel.key)) {
            indices.push(index);
          }
        });
        if (!indices.length) {
          const first = this.panels.findIndex(
            (panel) => panel.kind === "schema" && panel.count > 0
          );
          if (first !== -1) {
            indices.push(first);
          }
        }
        this.expandedPanels = indices;
        this.reviewPanel = undefined;
      });
    },
    /** Opens and scrolls to the section holding a field that failed validation. */
    revealInvalidField(propertyName) {
      const formName = Object.keys(this.schemas).find((name) => {
        const form = this.schemas[name];
        return !!(form && form.properties && form.properties[propertyName]);
      });
      if (!formName) {
        return;
      }
      const index = this.panels.findIndex((panel) => panel.key === formName);
      if (index === -1) {
        return;
      }
      if (this.expandedPanels.indexOf(index) === -1) {
        this.expandedPanels.push(index);
      }
      this.$nextTick(() => {
        const panel = this.$refs["panel-" + formName];
        const target = Array.isArray(panel) ? panel[0] : panel;
        if (target && this.$vuetify && this.$vuetify.goTo) {
          try {
            this.$vuetify.goTo(target, { offset: 40 });
          } catch (err) {
            // Scrolling is a nicety; the notification already named the field.
          }
        }
      });
    },
    async getBackendRootItems() {
      try {
          //clear values
          this.selectedItems = [];
          this.treeItems = [];
          if (!this.backendRoute) {
            console.error("Backend route is not set. Cannot fetch root items.");
            this.treeItems = [];
            return;
          }
          const response = await kaapanaApiService.kaapanaApiGet(this.backendRoute);
          if (response && response.data) {
            this.treeItems = response.data;
          } else {
            console.error("Unexpected response format:", response);
            this.treeItems = [];
          }
          } catch (err) {
          console.error("Failed to load backend data:", err);
          this.treeItems = [];
        }
    },
    async fetchChildren(item) {
      // This method is called when a node is expanded
      if (item.file || (item.children && item.children.length > 0)) {
        // Don't fetch for files or already loaded directories
        return;
      }

      try {
        // Fetch the children for this directory
        const response = await kaapanaApiService.kaapanaApiGet(this.backendRoute, {prefix :item.path});
        item.children = response.data;
      } catch (error) {
        console.error('Error fetching children:', error);
        // Set empty children to avoid repeated failed requests
        item.children = [];
      }
    },
    /**
    * Set the default value for VJsf schema (workflow form)
    * for the selected dag, if default value is availabe in
    * user settings from local storage
    * Default value in user settings should be under `workflows` key as follows:
    * dagName: {
    *    properties: {
    *            param1Name: 'param1 value',
    *            param2Name: 'param2 Value',
    *        },
    *        hideOnUI: ['param2Name'],  // if param2Name should be hidden on the workflow form in UI
    *    },
    * }
    * all the dag name and param names should be in camelCase in settings. Dag name and parameter name
    * in snakecase/dashcase from airflow backend will be converted in camelCase.
    * e.g. validate-dicoms -> validateDicoms
    * Here is a sample workflow settings example:
    * validateDicoms: {
    *    properties: {
    *            validator_algorithm: 'dciodvfy',
    *            exit_on_error: false,
    *            tags_whitelist: [],
    *        },
    *        hideOnUI: ['tags_whitelist'],    // tags-whitelist param won't be visible on the ui while selecting
    *                                        // workflow, but default parameter will be passed to airflow.
    *    },
    * }
    */
    processDefaultsFromSettings(schema) {
      if (!this.workflow_name) {
        return
      }

      var workflowName = this.toCamelCase(this.workflow_name);
      if (!this.workflowsSettings.hasOwnProperty(workflowName)) {
        return
      }

      var parsedSchema = JSON.parse(JSON.stringify(schema));
      if (parsedSchema.hasOwnProperty('workflow_form')) {
        const props = parsedSchema['workflow_form']['properties'];
        const wfOptions = this.workflowsSettings[workflowName];
        const defaults = wfOptions['properties']

        for (const [key, value] of Object.entries(props)) {
          if (defaults.hasOwnProperty(key)) {
            props[key]['default'] = defaults[key];
            // check if the option for the settings should be visible
            // on the UI.
            if (wfOptions.hideOnUI.includes(key)) {
              props[key]['x-style'] = "display: none;";
            }
          }
        }

        this.schemas['workflow_form']['properties'] = props;
      }
    },
    // other methods
    findRequiredFields(obj, result = [], prefix = "") {
      for (const key in obj) {
        const value = obj[key];
        const fullKey = prefix ? `${prefix}.${key}` : key;
        if (key === "oneOf") {
          continue;
        }
        if (key === "required" && Array.isArray(value)) {
          // JSON Schema spells required as a list next to `properties`; the
          // per-property `required: true` below is the other spelling the DAGs
          // use. Both have to land as `<form>.properties.<field>.required`,
          // which is the path shape the validator and panelHasRequired parse.
          value.forEach((name) => result.push(`${prefix}.properties.${name}.required`));
        } else if (value && typeof value === "object") {
          this.findRequiredFields(value, result, fullKey);
        } else if (key === "required") {
          result.push(fullKey);
        }
      }
      return result;
    },
    validConfirmation() {
      const formatted = this.formatFormData(this.formData);
      const failedConfirmations = []
      Object.entries(formatted).forEach(([formName, formValue]) => {
        if (
          formValue && typeof formValue === "object"
          && Object.prototype.hasOwnProperty.call(formValue, "confirmation")
        ) {
          const value = formValue.confirmation;
          if (value !== true) {
            failedConfirmations.push(formName);
          }
        }
      });

      return failedConfirmations
    },
    submissionValidator() {
      let valid_check = [];
      let invalid_fields = [];
      if (this.datasets_available !== true) {
        // NOT all checks have been successful --> return false
        const message = "The selected runner instances have no common allowed datasets!";
        this.$notify({
          type: "error",
          title: message,
        });
        return false;
      }
      if (this.$refs.executeWorkflow.validate()) {
        // validate dag_id and workflow_name in any cases
        // extract form name and attribute names of form_requiredFields
        for (let i = 0; i < this.form_requiredFields.length; i++) {
          const req_field = this.form_requiredFields[i];
          const substrings = req_field.split(".");
          let form_name = "";
          let req_prop_name = "";
          for (let i = 0; i < substrings.length; i++) {
            if (i === 0) {
              form_name = substrings[i];
            } else if (substrings[i] === "required") {
              req_prop_name = substrings[i - 1];
              break;
            }
          }
          // find req_prop_name in form_name and check if valid
          // The form key can be missing entirely: a required field without a
          // default gets no entry in formData until the user fills it in.
          if (this.formData[form_name] && this.formData[form_name].hasOwnProperty(req_prop_name)) {
            const fieldValue = this.formData[form_name][req_prop_name];

            // Validate arrays - check if array has at least one non-empty element
            // Validate all others, excluding null and "", but allowing 0 or false
            const isValid = Array.isArray(fieldValue)
              ? fieldValue.length > 0 && fieldValue.some(val => val && val.trim() !== "")
              : fieldValue !== null && fieldValue !== undefined && fieldValue !== "";

              if (isValid) {
                valid_check.push(true);
              } else {
              // inalid value --> set indicator to false
                valid_check.push(false);
                invalid_fields.push(req_prop_name);
            }
          } else {
            valid_check.push(false);
            invalid_fields.push(req_prop_name);
          }
        }
        if (valid_check.every((value) => value === true)) {
          // only enforce confirmations if all other required fields are OK
          const failedConfirmations = this.validConfirmation();
          if (failedConfirmations.length > 0) {
            this.$notify({
              type: "error",
              title: "Please accept all required confirmations before starting the workflow.",
              text: `Missing confirmation in: ${failedConfirmations.map((form) => this.humanizeFormName(form)).join(", ")}`,
            });
            return false;
          }
          // all checks have been successful --> start workflow & return true
          this.submitWorkflow();
          return true;
        } else {
          // Name the fields the way they are labelled on screen and open the
          // section holding the first one, instead of only raising a toast.
          const labels = invalid_fields.map((field) => this.fieldTitle(field));
          this.$notify({
            type: "error",
            title: `Please set required values for ${labels.join(", ")}!`,
          });
          this.revealInvalidField(invalid_fields[0]);
          return false;
        }
      } else {
        // NOT all checks have been successful --> return false
        const message = `Validation of form input values failed! Please set all required values!`;
        this.$notify({
          type: "error",
          title: message,
        });
        return false;
      }
    },
    /** One place to turn a failed request into something the user can act on. */
    handleLoadError(message, err) {
      console.log(err);
      this.loadError = message;
      this.loadingDags = false;
      this.loadingSchemas = false;
      this.$notify({
        type: "error",
        title: message,
      });
    },
    getKaapanaInstances() {
      kaapanaApiService
        .federatedClientApiPost("/get-kaapana-instances")
        .then((response) => {
          this.available_kaapana_instance_names = response.data
            .filter((instance) => {
              if (this.onlyLocal) {
                return !instance.remote;
              }
              return instance.allowed_dags.length !== 0 || !instance.remote;
            })
            .map(({ instance_name }) => instance_name);

          this.localKaapanaInstance = response.data
            .filter((instance) => {
              return !instance.remote;
            })
            .map(({ instance_name }) => instance_name)[0];
        })
        .catch((err) => {
          this.handleLoadError("The instances could not be loaded.", err);
        });
    },
    getKaapanaInstancesWithExternalDagAvailable() {
      kaapanaApiService
        .federatedClientApiPost("/get-kaapana-instances", {
          dag_id: this.external_dag_id,
        })
        .then((response) => {
          this.remote_instances_w_external_dag_available = response.data.map(
            ({ instance_name }) => instance_name
          );
          if (this.remote_instances_w_external_dag_available.length === 0) {
            this.$notify({
              title: `No registered remote instance with ${this.external_dag_id} as allowed DAG.`,
              type: "error",
            });
          }
        })
        .catch((err) => {
          console.log(err);
          this.$notify({
            type: "error",
            title: "The remote instances for this workflow could not be loaded.",
          });
        });
    },
    getDags() {
      this.loadingDags = true;
      kaapanaApiService
        .federatedClientApiPost("/get-dags", {
          instance_names: this.selected_kaapana_instance_names,
          kind_of_dags: this.kind_of_dags,
        })
        .then((response) => {
          this.available_dags = response.data;
          if (this.validDags.length > 0) {
            this.available_dags = response.data.filter(item => this.validDags.includes(item));
          }
          this.loadingDags = false;
        })
        .catch((err) => {
          this.handleLoadError("The available workflows could not be loaded.", err);
        });
    },
    // API Calls: Schemas
    getUiFormSchemas() {
      // remove 'undefined' from instance_names list
      this.loadingSchemas = true;
      kaapanaApiService
        .federatedClientApiPost("/get-ui-form-schemas", {
          workflow_name: this.workflow_name,
          instance_names: this.selected_kaapana_instance_names,
        })
        .then((response) => {
          this.schemas_dict = response.data;
          this.loadingSchemas = false;
        })
        .catch((err) => {
          this.handleLoadError("The workflow parameters could not be loaded.", err);
        });
    },
    getExternalUiFormSchemas() {
      kaapanaApiService
        .federatedClientApiPost("/get-ui-form-schemas", {
          workflow_name: this.workflow_name,
          dag_id: this.external_dag_id,
          instance_names:
            this.selected_remote_instances_w_external_dag_available,
        })
        .then((response) => {
          this.external_schemas = response.data[this.external_dag_id];
        })
        .catch((err) => {
          console.log(err);
          this.$notify({
            type: "error",
            title: "The parameters of the remote workflow could not be loaded.",
          });
        });
    },
    submitWorkflow() {
      // modify attributes remote_data and federated_data depending on instances
      this.federated_data = false;
      if (this.selected_remote_instances_w_external_dag_available.length) {
        this.formData["external_schema_instance_names"] =
          this.selected_remote_instances_w_external_dag_available;
        this.federated_data = true;
      }

      if (this.identifiers.length > 0) {
        this.formData["data_form"] = {
          identifiers: this.identifiers,
        };
      }
      if(this.hasBackendField){
        this.formData["backend_form"] ={
          selectedFilesAndFolders : this.selectedItems,
        };
      }
      this.submitting = true;
      kaapanaApiService
        .federatedClientApiPost("/workflow", {
          // The run label is optional in the form; the dag id is what the
          // platform used before it was editable.
          workflow_name: this.workflow_name || this.dag_id,
          dag_id: this.dag_id,
          instance_names: this.selected_kaapana_instance_names,
          conf_data: this.formatFormData(this.formData),
          federated: this.federated_data,
        })
        .then((response) => {
          this.$notify({
            type: "success",
            title: "Workflow successfully created!",
          });
          this.reset();
          if (this.identifiers.length > 0 || this.$route.name == "data-upload") {
            this.$emit("successful");
          } else {
            this.$router.push({ name: "workflows" });
          }
        })
        .catch((err) => {
          console.log(err);
          this.submitting = false;
          this.$notify({
            type: "error",
            title: "An error occured during the workflow creation!",
          });
        });
    },
    toCamelCase(target) {
      return target.replace(/(-|_)([a-z])/g, function (g) { return g[1].toUpperCase(); });
    },
  },
};
</script>

<!-- Add "scoped" attribute to limit CSS to this component only -->
<style scoped lang="scss">
.is-invalid {
  border: 1px solid red;
}

.workflow-execution__dag-id {
  font-family: monospace;
  font-size: 0.75rem;
}

.workflow-execution__review-label {
  min-width: 10rem;
}
</style>
