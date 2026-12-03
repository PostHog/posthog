use std::collections::HashMap;

use hogvm::{
    native_func, sync_execute, ExecutionContext, HogLiteral, HogVM, NativeFunction, Program,
    StepOutcome, VmError,
};
use serde_json::{json, Value};

fn stl_test_extensions() -> HashMap<String, NativeFunction> {
    [
        (
            "print",
            native_func(|_, args| {
                println!("{args:?}");
                Ok(HogLiteral::Null.into())
            }),
        ),
        (
            "assert_eq",
            native_func(|vm, args| {
                // Used in test programs
                let lhs = args.first().unwrap();
                let rhs = args.get(1).unwrap();
                if lhs
                    .equals(rhs, &vm.heap)
                    .expect("Could compare")
                    .try_into()
                    .expect("Could convert")
                {
                    Ok(HogLiteral::Null.into())
                } else {
                    panic!("{lhs:?} did not equal {rhs:?}")
                }
            }),
        ),
        (
            "assert",
            native_func(|vm, args| {
                // Used in test programs
                let condition = args.first().unwrap().deref(&vm.heap).unwrap();
                if *condition.try_as().expect("Could convert") {
                    Ok(HogLiteral::Null.into())
                } else {
                    panic!("Assertion failed")
                }
            }),
        ),
    ]
    .into_iter()
    .map(|(name, func)| (name.to_string(), func))
    .collect()
}

fn load_test_programs() -> Vec<(String, String)> {
    let test_program_path = std::env::current_dir()
        .unwrap()
        .join("tests/static/test_programs");

    let mut res = Vec::new();
    for file in test_program_path
        .read_dir()
        .expect("Could read test programs")
    {
        let file = file.unwrap();
        if !file.file_name().to_str().unwrap().ends_with(".hoge") {
            continue;
        }
        let name = file.file_name().to_str().unwrap().to_string();
        let code = std::fs::read_to_string(file.path()).unwrap();
        res.push((name, code));
    }
    res
}

pub fn test_globals() -> Value {
    json!({
        "test": "value",
        "an_array": [1, 2, 3],
        "a_string": "Hello, World!",
        "a_number": 42,
        "a_boolean": true,
        "a_null": null,
        "a_nested_object": {
            "nested_key": "nested_value"
        },
        "inputs": {
            "propertiesToHash": "email,phone,name",
            "hashDistinctId": true,
            "salt": "my-secret-salt",
        }
    })
}

#[test]
pub fn test_vm() {
    let programs = load_test_programs();
    for program in programs {
        let (name, code) = program;
        println!("Running: {name}");
        let parsed: Vec<Value> = serde_json::from_str(&code).unwrap();
        let program = Program::new(parsed).unwrap();
        let ctx = ExecutionContext::with_defaults(program)
            .with_ext_fns(stl_test_extensions())
            .with_globals(test_globals());
        let res = sync_execute(&ctx, false);
        println!("{res:?}");
        assert!(res.is_ok());
        assert!(matches!(res, Ok(Value::Bool(true))))
    }
}

#[test]
fn return_inside_try_unwinds_stale_throw_frames() {
    for (name, raw) in [
        (
            "single try block",
            r#"["_H", 1, 52, "helper", 0, 0, 24, 50, 7, 32, "ok", 38, 51, 39, 14, 36, 0, 32, "type", 45, 32, "caught", 38, 39, 2, 35, 49, 35, 35, 31, 38, 53, 0, 36, 0, 54, 0, 35, 32, "real error", 2, "Error", 1, 49, 35]"#,
        ),
        (
            "nested try blocks",
            r#"["_H", 1, 52, "helper", 0, 0, 49, 50, 29, 50, 7, 32, "ok", 38, 51, 39, 17, 36, 0, 32, "type", 45, 36, 0, 32, "inner", 38, 35, 39, 2, 35, 49, 35, 35, 51, 39, 17, 36, 0, 32, "type", 45, 36, 0, 32, "outer", 38, 35, 39, 2, 35, 49, 35, 35, 31, 38, 53, 0, 36, 0, 54, 0, 35, 32, "real error", 2, "Error", 1, 49, 35]"#,
        ),
    ] {
        let parsed: Vec<Value> = serde_json::from_str(raw).unwrap();
        let program = Program::new(parsed).unwrap();
        let ctx = ExecutionContext::with_defaults(program);
        let err = sync_execute(&ctx, false).expect_err(name);
        assert!(
            matches!(err.error, VmError::UncaughtException(ref t, ref m) if t == "Error" && m == "real error"),
            "{name}: unexpected error {:?}",
            err.error
        );
    }
}

#[test]
fn return_preserves_enclosing_caller_try_frame() {
    for (name, raw, expected) in [
        (
            "callee returning inside try",
            r#"["_H", 1, 52, "helper", 0, 0, 24, 50, 7, 32, "ok", 38, 51, 39, 14, 36, 0, 32, "type", 45, 32, "helper-caught", 38, 39, 2, 35, 49, 35, 35, 31, 38, 53, 0, 50, 15, 36, 0, 54, 0, 35, 32, "caller error", 2, "Error", 1, 49, 51, 39, 17, 36, 1, 32, "type", 45, 36, 1, 32, "message", 45, 38, 39, 2, 35, 49, 35, 35, 35]"#,
            "caller error",
        ),
        (
            "callee without try",
            r#"["_H", 1, 52, "helper", 0, 0, 3, 32, "ok", 38, 53, 0, 50, 15, 36, 0, 54, 0, 35, 32, "caller error", 2, "Error", 1, 49, 51, 39, 17, 36, 1, 32, "type", 45, 36, 1, 32, "message", 45, 38, 39, 2, 35, 49, 35, 35, 35]"#,
            "caller error",
        ),
        (
            "nested callee returning inside try",
            r#"["_H", 1, 52, "inner", 0, 0, 24, 50, 7, 32, "inner", 38, 51, 39, 14, 36, 0, 32, "type", 45, 32, "inner-caught", 38, 39, 2, 35, 49, 35, 35, 31, 38, 53, 0, 52, "outer", 0, 1, 35, 50, 15, 55, 0, 54, 0, 35, 32, "outer error", 2, "Error", 1, 49, 51, 39, 17, 36, 0, 32, "type", 45, 36, 0, 32, "message", 45, 38, 39, 2, 35, 49, 35, 35, 31, 38, 53, 1, true, 0, 36, 1, 54, 0, 38, 35, 57]"#,
            "outer error",
        ),
    ] {
        let parsed: Vec<Value> = serde_json::from_str(raw).unwrap();
        let program = Program::new(parsed).unwrap();
        let ctx = ExecutionContext::with_defaults(program);
        let result = sync_execute(&ctx, false).expect(name);
        assert_eq!(result, json!(expected), "{name}");
    }
}

#[test]
fn top_level_return_inside_try_clears_throw_frames() {
    let raw = r#"["_H", 1, 50, 7, 32, "done", 38, 51, 39, 14, 36, 0, 32, "type", 45, 32, "caught", 38, 39, 2, 35, 49, 35, 35]"#;
    let parsed: Vec<Value> = serde_json::from_str(raw).unwrap();
    let program = Program::new(parsed).unwrap();
    let ctx = ExecutionContext::with_defaults(program);
    let mut vm = HogVM::new(&ctx).unwrap();
    let result = loop {
        match vm.step().unwrap() {
            StepOutcome::Continue => {}
            StepOutcome::Finished(val) => break val,
            StepOutcome::NativeCall(name, args) => {
                ctx.execute_native_function_call(&mut vm, &name, args)
                    .unwrap();
            }
        }
    };
    assert_eq!(result, json!("done"));
    assert!(vm.snapshot().unwrap().throw_stack.is_empty());
}
