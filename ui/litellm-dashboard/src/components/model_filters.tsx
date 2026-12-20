import React, { useState, useEffect, useMemo, useRef } from "react";
import i18n from "@/i18n";
import { Card } from "@/components/ui/card";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SearchSelect } from "@/components/shared/SearchSelect";

interface ModelGroupInfo {
  model_group: string;
  providers: string[];
  max_input_tokens?: number;
  max_output_tokens?: number;
  input_cost_per_token?: number;
  output_cost_per_token?: number;
  mode?: string;
  tpm?: number;
  rpm?: number;
  supports_parallel_function_calling: boolean;
  supports_vision: boolean;
  supports_function_calling: boolean;
  supported_openai_params?: string[];
  is_public_model_group: boolean;
  [key: string]: any;
}

interface ModelFiltersProps {
  modelHubData: ModelGroupInfo[];
  onFilteredDataChange: (filteredData: ModelGroupInfo[]) => void;
  showFiltersCard?: boolean;
  className?: string;
}

const ModelFilters: React.FC<ModelFiltersProps> = ({
  modelHubData,
  onFilteredDataChange,
  showFiltersCard = true,
  className = "",
}) => {
  const [searchTerm, setSearchTerm] = useState<string>("");
  const [selectedProvider, setSelectedProvider] = useState<string>("");
  const [selectedMode, setSelectedMode] = useState<string>("");
  const [selectedFeature, setSelectedFeature] = useState<string>("");
  const previousFilteredDataRef = useRef<ModelGroupInfo[]>([]);

  // Helper functions to get unique values
  const getUniqueProviders = (data: ModelGroupInfo[]) => {
    const providers = new Set<string>();
    data.forEach((model) => {
      model.providers.forEach((provider) => providers.add(provider));
    });
    return Array.from(providers);
  };

  const getUniqueModes = (data: ModelGroupInfo[]) => {
    const modes = new Set<string>();
    data.forEach((model) => {
      if (model.mode) modes.add(model.mode);
    });
    return Array.from(modes);
  };

  const getUniqueFeatures = (data: ModelGroupInfo[]) => {
    const features = new Set<string>();
    data.forEach((model) => {
      Object.entries(model)
        .filter(([key, value]) => key.startsWith("supports_") && value === true)
        .forEach(([key]) => {
          const featureName = key
            .replace(/^supports_/, "")
            .split("_")
            .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
            .join(" ");
          features.add(featureName);
        });
    });
    return Array.from(features).sort();
  };

  // Memoized filtered data
  const filteredData = useMemo(() => {
    return (
      modelHubData?.filter((model) => {
        const matchesSearch = model.model_group.toLowerCase().includes(searchTerm.toLowerCase());
        const matchesProvider = selectedProvider === "" || model.providers.includes(selectedProvider);
        const matchesMode = selectedMode === "" || model.mode === selectedMode;

        // Check if model has the selected feature
        const matchesFeature =
          selectedFeature === "" ||
          Object.entries(model)
            .filter(([key, value]) => key.startsWith("supports_") && value === true)
            .some(([key]) => {
              const featureName = key
                .replace(/^supports_/, "")
                .split("_")
                .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
                .join(" ");
              return featureName === selectedFeature;
            });

        return matchesSearch && matchesProvider && matchesMode && matchesFeature;
      }) || []
    );
  }, [modelHubData, searchTerm, selectedProvider, selectedMode, selectedFeature]);

  // Update parent component when filtered data changes
  useEffect(() => {
    // Only call the callback if the filtered data actually changed
    const hasChanged =
      filteredData.length !== previousFilteredDataRef.current.length ||
      filteredData.some((model, index) => model.model_group !== previousFilteredDataRef.current[index]?.model_group);

    if (hasChanged) {
      previousFilteredDataRef.current = filteredData;
      onFilteredDataChange(filteredData);
    }
  }, [filteredData, onFilteredDataChange]);

  // Reset filters function
  const resetFilters = () => {
    setSearchTerm("");
    setSelectedProvider("");
    setSelectedMode("");
    setSelectedFeature("");
  };

  // Expose filter values and reset function

  const filtersContent = (
    <div className="flex flex-wrap gap-4 items-center">
      <div>
        <p className="text-sm font-medium mb-2">{i18n.t("ui.Search Models:")}</p>
        <input
          type="text"
          placeholder={i18n.t("ui.Search model names...")}
          value={searchTerm}
          onChange={(e) => setSearchTerm(e.target.value)}
          className="border rounded-md px-3 py-2 w-64 h-9 text-sm bg-background"
        />
      </div>
      <div>
        <p className="text-sm font-medium mb-2">{i18n.t("ui.Provider:")}</p>
        <SearchSelect
          aria-label={i18n.t("ui.Provider:")}
          placeholder={i18n.t("ui.All Providers")}
          options={(modelHubData ? getUniqueProviders(modelHubData) : []).map((provider) => ({
            value: provider,
            label: provider,
          }))}
          value={selectedProvider}
          onValueChange={setSelectedProvider}
          className="h-9 w-44"
        />
      </div>
      <div>
        <p className="text-sm font-medium mb-2">{i18n.t("ui.Mode:")}</p>
        <Select
          value={selectedMode}
          items={[
            { value: "", label: i18n.t("ui.All Modes") },
            ...(modelHubData ? getUniqueModes(modelHubData) : []).map((mode) => ({ value: mode, label: mode })),
          ]}
          onValueChange={(value) => setSelectedMode(value ?? "")}
        >
          <SelectTrigger aria-label={i18n.t("ui.Mode:")} className="w-36 bg-background">
            <SelectValue placeholder={i18n.t("ui.All Modes")} />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="">{i18n.t("ui.All Modes")}</SelectItem>
            {modelHubData &&
              getUniqueModes(modelHubData).map((mode) => (
                <SelectItem key={mode} value={mode}>
                  {mode}
                </SelectItem>
              ))}
          </SelectContent>
        </Select>
      </div>
      <div>
        <p className="text-sm font-medium mb-2">{i18n.t("ui.Features:")}</p>
        <SearchSelect
          aria-label={i18n.t("ui.Features:")}
          placeholder={i18n.t("ui.All Features")}
          options={(modelHubData ? getUniqueFeatures(modelHubData) : []).map((feature) => ({
            value: feature,
            label: feature,
          }))}
          value={selectedFeature}
          onValueChange={setSelectedFeature}
          className="h-9 w-48"
        />
      </div>

      {/* Clear filters button */}
      {(searchTerm || selectedProvider || selectedMode || selectedFeature) && (
        <div className="flex items-end">
          <button
            onClick={resetFilters}
            className="text-info hover:text-info/80 text-sm underline h-10 flex items-center"
          >
            {i18n.t("ui.Clear Filters")}</button>
        </div>
      )}
    </div>
  );

  if (showFiltersCard) {
    return <Card className={`mb-6 px-6 ${className}`}>{filtersContent}</Card>;
  }

  return <div className={className}>{filtersContent}</div>;
};

export default ModelFilters;
