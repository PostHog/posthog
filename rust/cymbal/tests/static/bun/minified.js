// @bun
function e(t,r){if(!t)throw Error("A greeting needs a name");return{text:r.shout?t.toUpperCase():t}}function o(){console.log(e("",{shout:!1}).text)}try{o()}catch(t){console.log(t.stack)}export{o as main};

//# debugId=03B517FF0A4236B764756E2164756E21
