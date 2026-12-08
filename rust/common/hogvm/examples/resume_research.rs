use std::collections::HashSet;
use std::io::{self, BufReader};

use hogvm::{execute_resumable, resume, ExecutionContext, Program, Resumable, VmSnapshot};
use serde_json::{json, Value};

fn main() {
    let input: Value = serde_json::from_reader(BufReader::new(io::stdin())).expect("JSON request");
    let program = Program::new(
        input["bytecode"]
            .as_array()
            .expect("bytecode array")
            .clone(),
    )
    .expect("program");
    let function = input["asyncFunction"]
        .as_str()
        .expect("async function name");
    let context = ExecutionContext::with_defaults(program)
        .with_coercing_comparisons()
        .with_async_functions(HashSet::from([function.to_string()]))
        .with_max_async_steps(8)
        .with_telemetry();

    let outcome = match input.get("state") {
        Some(value) => match serde_json::from_value::<VmSnapshot>(value.clone()) {
            Ok(state) => resume(&context, &state, input["value"].clone()),
            Err(error) => {
                println!("{}", json!({ "snapshotError": error.to_string() }));
                return;
            }
        },
        None => execute_resumable(&context),
    };

    let response = match outcome {
        Ok(Resumable::Suspended {
            function,
            args,
            state,
        }) => json!({ "function": function, "args": args, "state": state }),
        Ok(Resumable::Finished(value)) => json!({ "value": value }),
        Err(failure) => json!({ "error": failure.error.to_string() }),
    };
    println!("{response}");
}
