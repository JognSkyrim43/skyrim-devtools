// SPDX-License-Identifier: GPL-3.0-or-later
// COMMUNITY(alandtse/CommonLibSSE-NG@7c27a75da3eb0db080c1f1f63f6df1b7cd733c2a, GPL-3.0-or-later)
#include "game.h"
#include "state_common.h"

#include <algorithm>
#include <cmath>
#include <limits>

#undef GetObject

namespace
{
    using namespace devtools;
    using namespace devtools::view;
    using namespace RE::BSScript;

    const IFunction* FindMethod(const Object& instance, const RE::BSFixedString& name)
    {
        for (auto type = instance.GetTypeInfo(); type && type->IsLinkedValid(); type = type->GetParent()) {
            if (!instance.currentState.empty()) {
                const auto states = type->GetNamedStateIter();
                for (std::uint32_t i = 0; i < type->GetNumNamedStates(); ++i) {
                    if (states[i].name != instance.currentState) {
                        continue;
                    }
                    const auto methods = states[i].GetFuncIter();
                    for (std::uint32_t j = 0; j < states[i].GetNumFuncs(); ++j) {
                        if (methods[j].func && methods[j].func->GetName() == name) {
                            return methods[j].func.get();
                        }
                    }
                }
            }
            const auto methods = type->GetMemberFuncIter();
            for (std::uint32_t i = 0; i < type->GetNumMemberFuncs(); ++i) {
                if (methods[i].func && methods[i].func->GetName() == name) {
                    return methods[i].func.get();
                }
            }
        }
        return nullptr;
    }

    Variable PackArgument(const Json& value, const TypeInfo& type, std::uint32_t index)
    {
        Variable argument;
        if (type.IsBool() && value.is_boolean()) {
            argument.SetBool(value.get<bool>());
        } else if (type.IsInt() && value.is_number_integer() &&
                   value.get<double>() >= (std::numeric_limits<std::int32_t>::min)() &&
                   value.get<double>() <= (std::numeric_limits<std::int32_t>::max)()) {
            argument.SetSInt(value.get<std::int32_t>());
        } else if (type.IsFloat() && value.is_number() && std::isfinite(value.get<float>())) {
            argument.SetFloat(value.get<float>());
        } else if (type.IsString() && value.is_string()) {
            argument.SetString(value.get_ref<const std::string&>());
        } else {
            throw RpcError(code::invalidParams,
                "Argument " + std::to_string(index + 1) + " must be a supported " + type.TypeAsString());
        }
        return argument;
    }

    class Arguments final : public IFunctionArguments
    {
    public:
        explicit Arguments(std::vector<Variable> values) : values_(std::move(values)) {}

        bool operator()(RE::BSScrapArray<Variable>& out) const override
        {
            out.resize(static_cast<std::uint32_t>(values_.size()));
            std::ranges::copy(values_, out.begin());
            return true;
        }

    private:
        std::vector<Variable> values_;
    };

    class Completion final : public IStackCallbackFunctor
    {
    public:
        Completion(ReplyPtr reply, Json result, std::uint64_t epoch) :
            reply_(std::move(reply)), result_(std::move(result)), epoch_(epoch) {}

        void SetObject(const RE::BSTSmartPointer<Object>&) override {}

        void operator()(Variable value) override
        {
            if (state::epoch != epoch_) {
                reply_->Fail(code::staleEpoch, "The save changed during the Papyrus call");
                return;
            }
            if (value.IsInt()) {
                result_["value"] = value.GetSInt();
            } else if (value.IsFloat()) {
                result_["value"] = value.GetFloat();
            } else if (value.IsBool()) {
                result_["value"] = value.GetBool();
            } else if (value.IsString()) {
                result_["value"] = value.GetString();
            } else {
                result_["value"] = nullptr;
            }
            reply_->Ok(std::move(result_));
        }

    private:
        ReplyPtr reply_;
        Json result_;
        std::uint64_t epoch_;
    };

    void DispatchStatic(ReplyPtr reply, const char* script, const char* function, IFunctionArguments* args, Json result)
    {
        const auto vm = RE::BSScript::Internal::VirtualMachine::GetSingleton();
        RE::BSTSmartPointer<IStackCallbackFunctor> callback(new Completion(reply, std::move(result), state::epoch));
        if (!vm || !vm->DispatchStaticCall(script, function, args, callback)) {
            throw RpcError(code::notReady, std::string("Papyrus function unavailable: ") + script + "." + function);
        }
    }

    std::string SceneId(const Json& params)
    {
        if (!GetModuleHandleW(L"OStim.dll")) {
            throw RpcError(code::notReady, "OStim Standalone is not loaded");
        }
        const auto scene = Require<std::string>(params, "sceneId");
        if (scene.empty() || scene.size() > 128 || scene.find('\0') != std::string::npos) {
            throw RpcError(code::invalidParams, "Give one exact OStim scene ID");
        }
        return scene;
    }

    bool IsMcm(const Object& object)
    {
        for (auto type = object.GetTypeInfo(); type && type->IsLinkedValid(); type = type->GetParent()) {
            if (_stricmp(type->GetName(), "SKI_ConfigBase") == 0) return true;
        }
        return false;
    }

    const Variable* StoredValue(const Object& object, const std::string& name)
    {
        const RE::BSFixedString key(name);
        if (const auto value = object.GetProperty(key)) return value;
        return object.GetVariable(key);
    }

    Json SettingValue(const Variable& value)
    {
        if (value.IsBool()) return value.GetBool();
        if (value.IsInt()) return value.GetSInt();
        if (value.IsFloat()) return value.GetFloat();
        if (value.IsString()) return std::string(value.GetString());
        if (value.IsObject() && !value.IsNoneObject()) {
            if (const auto object = value.GetObject()) {
                const auto global = static_cast<const RE::TESGlobal*>(object->Resolve(static_cast<RE::VMTypeID>(RE::FormType::Global)));
                if (global) return global->value;
            }
        }
        return nullptr;
    }

    Json ListStoredFields(const Object& object)
    {
        Json names = Json::array();
        for (auto type = object.GetTypeInfo(); type && type->IsLinkedValid() &&
                _stricmp(type->GetName(), "SKI_ConfigBase") != 0; type = type->GetParent()) {
            const auto props = type->GetPropertyIter();
            for (std::uint32_t i = 0; i < type->GetNumProperties(); ++i) {
                if (object.GetProperty(props[i].name)) names.push_back(std::string(props[i].name.c_str()));
            }
            const auto variables = type->GetVariableIter();
            for (std::uint32_t i = 0; i < type->GetNumVariables(); ++i) {
                const std::string name = variables[i].name.c_str();
                if (!name.starts_with("::")) names.push_back(name);
            }
        }
        return names;
    }
}

DEVTOOLS_MODULE(QuestCall)
{
    RegisterDeferred("OStim.sceneActorCount", [](const Json& params, ReplyPtr reply) {
        AllowOnly(params, { "sceneId", "loadEpoch" });
        RequirePlayable(params);
        RE::FunctionArguments<RE::BSFixedString> args{ RE::BSFixedString(SceneId(params)) };
        DispatchStatic(reply, "OMetadata", "GetActorCount", &args, Json::object());
    }, { .thread = Thread::Main, .timeout = std::chrono::seconds(8) });

    RegisterDeferred("OStim.startScene", [](const Json& params, ReplyPtr reply) {
        AllowOnly(params, { "actors", "sceneId", "loadEpoch" });
        RequirePlayable(params);
        const auto scene = SceneId(params);
        const auto ids = Require<std::vector<Json>>(params, "actors");
        if (ids.empty() || ids.size() > 10) {
            throw RpcError(code::invalidParams, "Give 1 to 10 distinct actor reference IDs");
        }
        std::vector<RE::Actor*> actors;
        for (const auto& id : ids) {
            const auto form = RE::TESForm::LookupByID(ParseFormId(id, "actors"));
            const auto actor = form ? form->As<RE::Actor>() : nullptr;
            if (!actor || !actor->Is3DLoaded() || actor->IsDeleted() || actor->IsDisabled() || actor->IsDead() ||
                    std::ranges::find(actors, actor) != actors.end()) {
                throw RpcError(code::invalidParams, "Scene actors must be distinct, loaded, living references");
            }
            actors.push_back(actor);
        }
        RE::FunctionArguments<std::vector<RE::Actor*>, RE::BSFixedString, RE::TESObjectREFR*> args{
            std::move(actors), RE::BSFixedString(scene), nullptr };
        DispatchStatic(reply, "OThread", "QuickStart", &args, Json::object());
    }, { .thread = Thread::Main, .timeout = std::chrono::seconds(15) });

    RegisterDeferred("OStim.thread", [](const Json& params, ReplyPtr reply) {
        AllowOnly(params, { "threadId", "action", "loadEpoch" });
        RequirePlayable(params);
        if (!GetModuleHandleW(L"OStim.dll")) throw RpcError(code::notReady, "OStim Standalone is not loaded");
        const auto id = Require<std::int64_t>(params, "threadId");
        const auto action = Require<std::string>(params, "action");
        if (id < 0 || id > (std::numeric_limits<int>::max)() || (action != "scene" && action != "stop")) {
            throw RpcError(code::invalidParams, "Give a nonnegative thread ID and action scene or stop");
        }
        RE::FunctionArguments<int> args{ static_cast<int>(id) };
        DispatchStatic(reply, "OThread", action == "scene" ? "GetScene" : "Stop", &args, Json::object());
    }, { .thread = Thread::Main, .timeout = std::chrono::seconds(8) });

    RegisterDeferred("MCM.get", [](const Json& params, ReplyPtr reply) {
        AllowOnly(params, { "mod", "setting", "loadEpoch" });
        RequirePlayable(params);
        const auto mod = Optional<std::string>(params, "mod", "");
        const auto setting = Optional<std::string>(params, "setting", "");
        if (mod.size() > 128 || setting.size() > 128 || mod.find('\0') != std::string::npos ||
                setting.find('\0') != std::string::npos || (mod.empty() && !setting.empty())) {
            throw RpcError(code::invalidParams, "Use a menu or script name and an optional stored setting name");
        }
        const auto vm = RE::BSScript::Internal::VirtualMachine::GetSingleton();
        if (!vm) throw RpcError(code::notReady, "The Papyrus VM is not ready");
        Json menus = Json::array();
        RE::BSTSmartPointer<Object> match;
        Json matched;
        {
            RE::BSSpinLockGuard guard(vm->attachedScriptsLock);
            for (const auto& entry : vm->attachedScripts) {
                for (const auto& attached : entry.second) {
                    const auto object = attached.get();
                    if (!object || !IsMcm(*object)) continue;
                    const auto title = object->GetProperty("ModName");
                    if (!title || !title->IsString() || title->GetString().empty()) continue;
                    const std::string name(title->GetString());
                    const auto script = object->GetTypeInfo()->GetName();
                    Json menu{ { "mod", name }, { "script", script } };
                    if (mod.empty()) {
                        menus.push_back(std::move(menu));
                    } else if (_stricmp(mod.c_str(), name.c_str()) == 0 || _stricmp(mod.c_str(), script) == 0 ||
                            (_stricmp(mod.c_str(), "OStim") == 0 && _stricmp(script, "OSexIntegrationMCM") == 0)) {
                        if (match) throw RpcError(code::invalidParams, "Multiple MCM instances match this name");
                        match.reset(object);
                        matched = std::move(menu);
                    }
                }
            }
        }
        if (mod.empty()) {
            reply->Ok(Json{ { "menus", std::move(menus) } });
            return;
        }
        if (!match) throw RpcError(code::notFound, "No initialized SkyUI MCM found for " + mod);
        const bool ostim = _stricmp(match->GetTypeInfo()->GetName(), "OSexIntegrationMCM") == 0;
        if (setting.empty()) {
            matched["fields"] = ListStoredFields(*match);
            if (ostim) {
                matched["fields"].push_back("DefaultStrapOn");
                matched["fields"].push_back("PlayerStrapOn");
            }
            reply->Ok(std::move(matched));
            return;
        }
        matched["setting"] = setting;
        if (ostim && (_stricmp(setting.c_str(), "DefaultStrapOn") == 0 || _stricmp(setting.c_str(), "PlayerStrapOn") == 0)) {
            const auto id = _stricmp(setting.c_str(), "DefaultStrapOn") == 0 ? 1 : 7;
            auto args = RE::MakeFunctionArguments(int{ id }, RE::BSFixedString("strapon"));
            DispatchStatic(reply, "OData", "GetEquipObjectName", args, std::move(matched));
            return;
        }
        const Object* source = match.get();
        RE::BSTSmartPointer<Object> linked;
        auto field = setting;
        if (const auto dot = setting.find('.'); dot != std::string::npos) {
            const auto link = StoredValue(*source, setting.substr(0, dot));
            if (link && link->IsObject() && !link->IsNoneObject()) linked = link->GetObject();
            if (!linked) throw RpcError(code::notFound, "The backing script property is not bound");
            source = linked.get();
            field = setting.substr(dot + 1);
        }
        const auto value = StoredValue(*source, field);
        if (!value) throw RpcError(code::notFound, "No stored field " + setting);
        matched["value"] = SettingValue(*value);
        if (matched["value"].is_null()) {
            matched["linkedFields"] = value->IsObject() && !value->IsNoneObject() && value->GetObject() ?
                ListStoredFields(*value->GetObject()) : Json::array();
            matched["reason"] = "not-a-scalar";
        }
        reply->Ok(std::move(matched));
    }, { .thread = Thread::Main, .timeout = std::chrono::seconds(8) });

    RegisterDeferred("Camera.cinematic", [](const Json& params, ReplyPtr reply) {
        AllowOnly(params, { "action", "loadEpoch" });
        RequirePlayable(params);
        const auto action = Require<std::string>(params, "action");
        const char* function = nullptr;
        if (action == "active") function = "IsActive";
        else if (action == "watched") function = "WatchedScene";
        else if (action == "stop") function = "Stop";
        else if (action == "resume") function = "Start";
        else if (action == "toggleWatch") function = "WatchToggle";
        else throw RpcError(code::invalidParams, "Unknown cinematic camera action");
        if (!GetModuleHandleW(L"CinematicOStimCamera.dll")) {
            reply->Ok(Json{ { "available", false } });
            return;
        }
        Json result{ { "available", true } };
        if (action == "watched") {
            auto args = RE::MakeFunctionArguments(RE::BSFixedString("OStim"));
            DispatchStatic(reply, "CinematicOStimCamera", function, args, std::move(result));
        } else {
            auto args = RE::MakeFunctionArguments();
            DispatchStatic(reply, "CinematicOStimCamera", function, args, std::move(result));
        }
    }, { .thread = Thread::Main, .timeout = std::chrono::seconds(5) });

    RegisterDeferred("Quest.call", [](const Json& params, ReplyPtr reply) {
        AllowOnly(params, { "formID", "editorID", "script", "function", "args", "loadEpoch" });
        RequirePlayable(params);
        const auto quest = RequireForm(params)->As<RE::TESQuest>();
        if (!quest) {
            throw RpcError(code::invalidParams, "The specified form is not a quest");
        }
        const auto script = Require<std::string>(params, "script");
        const auto function = Require<std::string>(params, "function");
        const auto values = Optional<Json>(params, "args", Json::array());
        if (script.empty() || function.empty() || script.size() > 128 || function.size() > 128 ||
            script.find('\0') != std::string::npos || function.find('\0') != std::string::npos ||
            !values.is_array() || values.size() > 32) {
            throw RpcError(code::invalidParams, "Provide a script and function name and up to 32 arguments");
        }

        const auto vm = RE::BSScript::Internal::VirtualMachine::GetSingleton();
        const auto policy = vm ? vm->GetObjectHandlePolicy() : nullptr;
        if (!policy) {
            throw RpcError(code::notReady, "The Papyrus VM is not ready");
        }
        const auto handle = policy->GetHandleForObject(RE::FormType::Quest, quest);
        RE::BSTSmartPointer<Object> object;
        if (handle == policy->EmptyHandle() || !vm->FindBoundObject(handle, script.c_str(), object) || !object) {
            throw RpcError(code::notFound, "Papyrus script is not bound to this quest: " + script);
        }
        const RE::BSFixedString name(function);
        const auto method = FindMethod(*object, name);
        if (!method) {
            throw RpcError(code::notFound, "Papyrus instance function not found: " + script + "." + function);
        }
        if (values.size() != method->GetParamCount()) {
            throw RpcError(code::invalidParams, "Pass all " + std::to_string(method->GetParamCount()) +
                " Papyrus arguments, including any with defaults");
        }

        std::vector<Variable> packed;
        for (std::uint32_t i = 0; i < values.size(); ++i) {
            RE::BSFixedString parameterName;
            TypeInfo type;
            method->GetParam(i, parameterName, type);
            packed.push_back(PackArgument(values[i], type, i));
        }
        Arguments args(std::move(packed));
        Json result{ { "formID", Hex(quest->GetFormID()) }, { "editorID", Name(quest->GetFormEditorID()) },
            { "script", script }, { "function", function } };
        RE::BSTSmartPointer<IStackCallbackFunctor> callback(new Completion(reply, std::move(result), state::epoch));
        if (!vm->DispatchMethodCall(object, name, &args, callback)) {
            throw RpcError(code::notReady, "The Papyrus VM rejected the method dispatch");
        }
    }, { .thread = Thread::Main, .timeout = std::chrono::seconds(15) });
}
