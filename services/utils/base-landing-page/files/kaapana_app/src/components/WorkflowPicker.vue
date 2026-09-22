<!--
  Left pane of the Run Workflow page: search field plus the workflows the backend
  offered, grouped by the categories of the workflow catalog.

  Purely presentational - it owns no API state. The parent passes the DAG ids it
  fetched and receives the selected one back, which is what lets the same parent
  component keep working when it is embedded as a dialog with the picker hidden.
-->
<template>
  <div class="workflow-picker d-flex flex-column">
    <v-text-field
      v-model="query"
      prepend-inner-icon="mdi-magnify"
      label="Search workflows"
      aria-label="Search workflows"
      clearable
      dense
      outlined
      hide-details
      class="mb-2"
    ></v-text-field>

    <div class="text-caption grey--text mb-1">
      {{ countLabel }}
    </div>

    <div class="workflow-picker__list" :class="{ 'workflow-picker__list--compact': compact }">
      <v-list dense nav>
        <template v-for="group in groups">
          <v-subheader :key="'header-' + group.category" class="text-uppercase">
            {{ group.category }}
          </v-subheader>
          <v-list-item
            v-for="workflow in group.workflows"
            :key="workflow.dagId"
            :input-value="workflow.dagId === value"
            color="primary"
            @click="$emit('input', workflow.dagId)"
          >
            <v-list-item-content>
              <v-list-item-title>{{ workflow.meta.title }}</v-list-item-title>
              <v-list-item-subtitle class="workflow-picker__dag-id">
                {{ workflow.dagId }}
              </v-list-item-subtitle>
            </v-list-item-content>
          </v-list-item>
        </template>
      </v-list>

      <p v-if="!groups.length" class="text-caption grey--text text-center my-4">
        No workflow matches "{{ query }}".
      </p>
    </div>
  </div>
</template>

<script>
import { groupWorkflows, matchesWorkflowQuery } from "@/static/workflowCatalog";

export default {
  name: "WorkflowPicker",
  props: {
    // Currently selected dag id, or null.
    value: {
      type: String,
      default: null,
    },
    // The dag ids the backend offered for the selected runner instances.
    dags: {
      type: Array,
      default: () => [],
    },
    // Set when the picker is stacked above the form in a narrow dialog, where
    // a list of full height would push the form itself out of view.
    compact: {
      type: Boolean,
      default: false,
    },
  },
  data() {
    return {
      query: "",
    };
  },
  computed: {
    groups() {
      // v-text-field with `clearable` writes null, not "", when cleared.
      const query = this.query || "";
      return groupWorkflows(this.dags.filter((dagId) => matchesWorkflowQuery(dagId, query)));
    },
    matchCount() {
      return this.groups.reduce((total, group) => total + group.workflows.length, 0);
    },
    countLabel() {
      if (this.matchCount === this.dags.length) {
        return `${this.dags.length} workflow${this.dags.length === 1 ? "" : "s"}`;
      }
      return `${this.matchCount} of ${this.dags.length} workflows`;
    },
  },
  methods: {
    clearQuery() {
      this.query = "";
    },
  },
};
</script>

<style scoped lang="scss">
.workflow-picker__list {
  // Keeps the form pane reachable without scrolling past a long workflow list.
  max-height: 60vh;
  overflow-y: auto;
}

.workflow-picker__list--compact {
  max-height: 30vh;
}

.workflow-picker__dag-id {
  font-family: monospace;
  font-size: 0.75rem;
}
</style>
