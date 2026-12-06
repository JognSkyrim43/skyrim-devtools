// SPDX-License-Identifier: GPL-3.0-or-later
// COMMUNITY(alandtse/CommonLibSSE-NG@7c27a75da3eb0db080c1f1f63f6df1b7cd733c2a, GPL-3.0-or-later)
#include "game.h"
#include "state_common.h"

#include <algorithm>
#include <cmath>
#include <limits>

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
}

DEVTOOLS_MODULE(QuestCall)
{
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
